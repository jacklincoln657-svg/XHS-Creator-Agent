"""创作经验库（CreatorMemory）管理 API。

与 `routes_module_b_experiment` 平行，**独立 router**。
管理页可见**全部**状态（含 provisional）；
下游注入过滤规则在 `creator_memory_injection`，与此**分离**。

账号隔离
--------
本 API **不接受**调用方直接声明 `owner_account_key` 作为身份验证依据。
- 列表 / 详情：必须提供 `account_id`（YAML 账号），由服务端解析绑定；
  未绑定 → 返回空列表 / 404。
- 生成候选：必须提供 `experiment_id`，由服务端沿
  Experiment → AnalysisRun → Dataset 追溯真实账号。
"""

from __future__ import annotations

from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.models.creator_memory import (
    ALL_STATUSES,
    CreatorMemoryEntry,
    MemoryScopeLevel,
)
from app.services.creator_memory_candidates import (
    build_candidate_from_creator,
    build_candidate_from_experience_candidate,
    build_candidate_from_experiment,
)
from app.services.creator_memory_review import ReviewError, review_and_save
from app.services.creator_memory_store import (
    CreatorMemoryError,
    list_entries,
    load_entry,
    save_entry,
)
from app.services.own_account_opencli import utc_now_iso

router = APIRouter(prefix="/api/creator-memory", tags=["CreatorMemory"])


class EntryListResult(BaseModel):
    account_id: str = ""
    owner_account_key: str = ""
    bound: bool = False
    count: int = 0
    entries: List[CreatorMemoryEntry] = Field(default_factory=list)


class AccountBinding(BaseModel):
    account_id: str = ""
    # 可读名称（来自 YAML profile.niche）。为空时前端回退到 account_id。
    display_name: str = ""
    file: str = ""
    owner_account_key: str = ""
    bound: bool = False
    # 模拟身份标记：true 表示该绑定属于内部模拟创作者环境。
    # UI 必须据此把模拟身份与「真实账号绑定」区分开，禁止混标。
    simulated: bool = False


class AccountListResult(BaseModel):
    accounts: List[AccountBinding] = Field(default_factory=list)


class MemoryReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(
        ...,
        description="promote | weaken | retire | reject | set_assertion",
    )
    review_note: str = ""
    reviewed_by: str = ""
    assertion_level: Optional[str] = None


class CreatorEntryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str = Field(..., description="YAML 账号 id（需已绑定 owner_account_key）")
    conclusion: str = Field(..., description="一句话经验")
    scope_note: str = Field(..., description="适用范围说明")
    creator_rationale: str = Field(
        "",
        description=(
            "创作者自述来源的判断依据。creator_confirmed 来源**必须**填写，"
            "否则无法审核。"
        ),
    )
    direction_ids: List[str] = Field(default_factory=list)
    direction_names: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)


class CandidateFromExperimentRequest(BaseModel):
    """从 Stage 3 实验生成候选。

    **只接受 experiment_id**：身份、证据、来源快照全部由后端追溯完成。
    不接受 owner_account_key / account_role / assertion_level ——
    前端不得自行声明身份与可信程度。

    `extra="forbid"`：多余字段直接报错，而不是被静默忽略。
    """

    model_config = ConfigDict(extra="forbid")

    experiment_id: str = Field(..., description="已 evaluated 的实验 id")
    account_id: str = Field(
        "",
        description=(
            "可选：YAML 账号 id。若提供则其 owner_account_key 必须与"
            "Dataset 追溯出的账号一致，否则拒绝写入。"
        ),
    )


class CandidateFromExperienceRequest(BaseModel):
    """从模块 B 的经验候选生成 CreatorMemory candidate。

    **只接受 analysis_id + candidate_id**：身份、证据、来源快照全部由后端追溯完成。
    不接受 owner_account_key / account_role / assertion_level / status ——
    前端不得自行声明身份与可信程度。

    `analysis_id` 必需：候选 id 每次分析重新生成（无稳定引用），
    只有配合 analysis_id 才能反查 Dataset 身份与内容方向。

    `extra="forbid"`：多余字段直接报错，而不是被静默忽略。
    """

    model_config = ConfigDict(extra="forbid")

    analysis_id: str = Field(..., description="经验候选所属的分析记录 id")
    candidate_id: str = Field(..., description="经验候选 id")
    account_id: str = Field(
        "",
        description=(
            "可选：YAML 账号 id。若提供则其 owner_account_key 必须与"
            "Dataset 追溯出的账号一致，否则拒绝写入。"
        ),
    )


class CandidateResult(BaseModel):
    ok: bool = False
    memory_id: str = ""
    entry: Optional[CreatorMemoryEntry] = None
    reason: str = ""


def _resolve_key(account_id: str) -> str:
    """按 YAML 账号解析 owner_account_key；未绑定返回空串。

    每次调用时**动态解析**（而非导入时捕获），
    便于测试替换，也避免模块加载顺序造成的绑定时机问题。
    """
    from app.services.creator_memory_account import (
        resolve_owner_account_key_from_yaml as _resolve,
    )

    return _resolve(account_id)


@router.get("/accounts", response_model=AccountListResult)
async def list_accounts():
    """列出所有 YAML 账号及其 CreatorMemory 绑定状态。"""
    from app.services.creator_memory_account import list_bound_accounts as _list

    rows = []
    for a in _list():
        rows.append(
            AccountBinding(
                account_id=a.get("account_id") or "",
                display_name=a.get("display_name") or "",
                file=a.get("file") or "",
                owner_account_key=a.get("owner_account_key") or "",
                bound=bool(a.get("bound")),
                simulated=bool(a.get("simulated")),
            )
        )
    return AccountListResult(accounts=rows)


@router.get("/entries", response_model=EntryListResult)
async def get_entries(
    account_id: str = "",
    status: str = "",
    direction_id: str = "",
    limit: int = 200,
):
    """列出某账号的经验（管理页可见全部状态）。"""
    aid = (account_id or "").strip()
    key = _resolve_key(aid)
    if not key:
        return EntryListResult(
            account_id=aid, owner_account_key="", bound=False, count=0, entries=[]
        )
    if status and status not in ALL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status 非法：{status}；仅支持 {', '.join(ALL_STATUSES)}",
        )
    rows = list_entries(
        key, status=(status or None), direction_id=direction_id, limit=limit
    )
    return EntryListResult(
        account_id=aid,
        owner_account_key=key,
        bound=True,
        count=len(rows),
        entries=rows,
    )


@router.get("/entries/{memory_id}", response_model=CreatorMemoryEntry)
async def get_entry(memory_id: str, account_id: str = ""):
    """读取单条经验。账号不匹配 → 404（防越权）。"""
    key = _resolve_key(account_id)
    if not key:
        raise HTTPException(status_code=404, detail="账号未绑定 CreatorMemory")
    rec = load_entry(key, memory_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="经验不存在")
    return rec


@router.post("/entries", response_model=CandidateResult)
async def create_entry(req: CreatorEntryCreateRequest):
    """创作者主动录入经验 → candidate。"""
    key = _resolve_key(req.account_id)
    if not key:
        raise HTTPException(
            status_code=400,
            detail=f"账号 {req.account_id} 未绑定 owner_account_key，不得写入",
        )
    entry, reason = build_candidate_from_creator(
        owner_account_key=key,
        conclusion=req.conclusion,
        scope_note=req.scope_note,
        creator_rationale=req.creator_rationale,
        direction_ids=req.direction_ids,
        direction_names=req.direction_names,
        limitations=req.limitations,
        now=utc_now_iso(),
    )
    if entry is None:
        raise HTTPException(status_code=400, detail=reason)
    try:
        saved = save_entry(key, entry)
    except CreatorMemoryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return CandidateResult(ok=True, memory_id=saved.memory_id, entry=saved, reason="")


@router.post("/candidates/from-experiment", response_model=CandidateResult)
async def create_candidate_from_experiment(req: CandidateFromExperimentRequest):
    """从已完成评估的 Stage 3 实验生成一条 CreatorMemory candidate。

    **只接受 experiment_id**。后端完成：
    Experiment → AnalysisRun → Dataset 身份追溯 →
    账号四项校验 → 证据重核验 → 数据质量门槛 → 来源快照 → 落盘。

    前端**不得**传入 owner_account_key / account_role / assertion_level。
    """
    from app.services.module_b_experiment_store import load_experiment

    exp = load_experiment(req.experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="实验不存在")
    entry, reason = build_candidate_from_experiment(
        exp, yaml_account_id=req.account_id
    )
    if entry is None:
        raise HTTPException(status_code=400, detail=reason)
    try:
        saved = save_entry(entry.owner_account_key, entry)
    except CreatorMemoryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return CandidateResult(ok=True, memory_id=saved.memory_id, entry=saved, reason="")


@router.post("/candidates/from-experience", response_model=CandidateResult)
async def create_candidate_from_experience(req: CandidateFromExperienceRequest):
    """从模块 B 的经验候选生成一条 CreatorMemory candidate。

    **只接受 analysis_id + candidate_id**。后端完成：
    AnalysisRun → Dataset 身份追溯 → 候选归属校验 → YAML 账号一致性比对 →
    拒绝信号闸门 → 数据质量门槛 → 证据重核验 → 合成数据拦截 →
    保守方向反查 → 来源快照 → 并存关系提示（只提示不处置）→ 落盘。

    结果状态固定为 `candidate`，**绝不**直接产生 `confirmed`；
    晋升必须经既有审核流程（`/entries/{memory_id}/review`）。

    前端**不得**传入 owner_account_key / account_role / assertion_level / status。
    """
    from app.services.module_b_analysis_store import load_analysis

    analysis = load_analysis(req.analysis_id)
    if analysis is None:
        raise HTTPException(status_code=404, detail="分析记录不存在")

    cand = None
    for c in analysis.experience_candidates or []:
        if c.candidate_id == req.candidate_id:
            cand = c
            break
    if cand is None:
        raise HTTPException(
            status_code=404, detail=f"分析记录中不存在经验候选：{req.candidate_id}"
        )

    entry, reason = build_candidate_from_experience_candidate(
        cand,
        analysis_id=req.analysis_id,
        yaml_account_id=req.account_id,
        now=utc_now_iso(),
    )
    if entry is None:
        raise HTTPException(status_code=400, detail=reason)
    try:
        saved = save_entry(entry.owner_account_key, entry)
    except CreatorMemoryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return CandidateResult(ok=True, memory_id=saved.memory_id, entry=saved, reason="")


@router.post("/entries/{memory_id}/review", response_model=CreatorMemoryEntry)
async def review_entry(memory_id: str, req: MemoryReviewRequest, account_id: str = ""):
    """执行审核操作（promote / weaken / retire / reject / set_assertion）。"""
    key = _resolve_key(account_id)
    if not key:
        raise HTTPException(status_code=400, detail="账号未绑定 CreatorMemory")
    rec = load_entry(key, memory_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="经验不存在")
    try:
        updated = review_and_save(
            rec,
            action=req.action,
            review_note=req.review_note,
            reviewed_by=req.reviewed_by,
            updated_at=utc_now_iso(),
            assertion_level=req.assertion_level,  # type: ignore[arg-type]
        )
    except ReviewError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except CreatorMemoryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return updated


__all__ = ["router"]
