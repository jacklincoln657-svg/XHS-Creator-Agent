"""研究会话与创作交接 API。"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.models.schemas import (
    CreationHandoffCreateRequest,
    CreationHandoffRecord,
    CreationHandoffResolveResponse,
    EvidenceDrilldownResponse,
    ExternalResearchAssessRunRequest,
    ExternalResearchAssessRunResponse,
    MaterialChatRequest,
    MaterialChatResponse,
    MaterialSelectionRequest,
    MaterialSelectionResponse,
    NoteItem,
    ResearchSessionCreateRequest,
    ResearchSessionMessage,
    ResearchSessionPatchRequest,
    ResearchSessionRecord,
    # ⚠️ 模块 C · P4 · A7：`ResearchSessionStage` 必须显式导入 ——
    #    `InsightSessionSummary.stage` 用它做类型注解；
    #    缺了它 ⇒ Pydantic 把它当**未解析的前向引用**
    #    ⇒ `InsightSessionSummary.model_validate` 抛
    #    "not fully defined"（洞察历史端点 500）。
    ResearchSessionStage,
    ResearchSessionSummary,
    ResearchStatusResponse,
    ResearchTopicsReadResponse,
    ResearchTopicsRequest,
    ResearchAuthorizationRequest,
)
from app.models.schemas import ResearchNoteDetail, ResearchNoteIndexResponse
from app.services.research import handoff_store, session_store
from app.services.research import material_chat_service
from app.services.research.run_executor import cancel_run

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Research Session"])


class ResearchSessionDeleteResponse(BaseModel):
    ok: bool = True
    research_session_id: str
    cancelled_run_ids: List[str] = Field(default_factory=list)


@router.get(
    "/research-sessions",
    response_model=List[ResearchSessionSummary],
    summary="历史研究会话列表（task1/task2…按创建序编号）",
)
async def list_research_sessions(limit: int = 80) -> List[ResearchSessionSummary]:
    rows = session_store.list_session_summaries(limit=limit)
    return [ResearchSessionSummary.model_validate(r) for r in rows]


class InsightSessionSummary(BaseModel):
    """洞察历史会话列表项（**独立模型** —— 不动共享的 `ResearchSessionSummary`）。"""

    research_session_id: str
    user_goal_raw: str = ""
    stage: ResearchSessionStage = "created"
    active_run_id: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    message_count: int = 0
    has_report: bool = False


@router.get(
    "/research-sessions/insight-history",
    response_model=List[InsightSessionSummary],
    summary="洞察路径历史会话列表（**只含** research_path=insight）",
)
async def list_insight_research_sessions(
    limit: int = 50,
) -> List[InsightSessionSummary]:
    """列出**洞察路径**的历史会话（模块 C · P4 · A7）。

    ## ⚠️ 与 `GET /research-sessions` 的关系

    | 项 | `GET /research-sessions` | 本端点 |
    |---|---|---|
    | 返回范围 | 创作 + 洞察（混合） | **只含洞察**（服务端过滤） |
    | 摘要模型 | `ResearchSessionSummary`（共享） | **`InsightSessionSummary`**（独立） |
    | 创作侧行为 | **完全不变** | **完全不影响** |

    ⚠️ **为什么新增独立端点**（而不是给共享摘要加 `research_path` 字段）：
    给共享模型加字段会改变**创作路径**的响应体 ⇒ 违反「不改创作路径默认 API 行为」。
    ⇒ 洞察用**独立只读端点 + 独立模型**，创作侧零影响。
    """
    rows = session_store.list_insight_session_summaries(limit=limit)
    return [InsightSessionSummary.model_validate(r) for r in rows]


def _session_or_404(session_id: str) -> dict:
    if not session_store.is_valid_session_id(session_id):
        raise HTTPException(status_code=400, detail="invalid research_session_id")
    rec = session_store.load_session(session_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="research session not found")
    return rec


def _dump_material_refs(mr: Any) -> Dict[str, Any]:
    """把 `material_refs` 序列化成**可落盘**的 dict。

    ## 为什么不能直接用 `model_dump()`

    ⚠️ **A 方案（2026-11-26）**：`MaterialNoteMeta.selected_for_writing` 是**三态**：

    | 值 | 含义 |
    |---|---|
    | `None` | **从未有过选材标记**（历史会话） |
    | `False` | 用户**主动取消** |
    | `True` | 明确选中 |

    `model_dump()` 会把 `None` **原样写进磁盘** ⇒ 历史会话的「未设置」语义
    被静默改写（后续读取时 `has_explicit_flag` 会判 True
    ⇒ 从「回退全量交全部材料」变成「交零篇」）。

    ⚠️ 之前 `bool = False` 时更糟：`model_dump()` 把「字段缺失」补成 `False`
    ⇒ **历史会话被写成「用户主动取消全部」** ⇒ 同样交零篇，
    且绕过 `no_material_selected` 闸门。

    ## 本函数的规则

    **只针对 `selected_for_writing` 做处理**（不全局 `exclude_none` ——
    其它字段的 `None` 有各自含义，如 `run_id=None` 是合法值，必须保留）。

    | 输入 | 落盘 |
    |---|---|
    | `selected_for_writing=True` | `True` |
    | `selected_for_writing=False` | `False` |
    | `selected_for_writing=None` | **不写该键**（保持「未设置」） |

    ## 入参兼容

    既接受 `EvidenceRefs` 模型，也接受**已经是 dict** 的形态
    （`ResearchSessionPatchRequest.model_dump()` 已把它转成 dict）。
    """
    data = mr.model_dump() if hasattr(mr, "model_dump") else dict(mr or {})
    notes = data.get("notes")
    if isinstance(notes, list):
        cleaned = []
        for n in notes:
            if isinstance(n, dict) and n.get("selected_for_writing") is None:
                # ⚠️ `None` = 未设置 ⇒ **不落盘该键**，保留「历史会话」语义
                n = {k: v for k, v in n.items() if k != "selected_for_writing"}
            cleaned.append(n)
        data["notes"] = cleaned
    return data


def _pack_has_creation_commit(pack: Optional[Dict[str, Any]]) -> bool:
    """`intent_pack` 里是否有**创作承诺**（`confirmed_title` / `confirmed_angle`）。

    ⚠️ **S8 批次 4 · 出口③**：只用于判断「要不要绑定任务归属」。
    ⚠️ `research_findings_selection` **不参与**（计划 §7.4：
    「确认发现」≠「决定以它为题写稿」）。
    """
    if not isinstance(pack, dict):
        return False
    if str(pack.get("confirmed_title") or "").strip():
        return True
    if str(pack.get("confirmed_angle") or "").strip():
        return True
    return False


def _pack_commit_changed(
    old_pack: Optional[Dict[str, Any]],
    new_pack: Optional[Dict[str, Any]],
) -> bool:
    """本轮用户是否**重新确认**了创作方向（`confirmed_title` / `confirmed_angle` 变化）。

    ⚠️ **S8 批次 4 · 出口③**：用于区分两种情形 ——
    | 情形 | 含义 | 归属绑定 |
    |---|---|---|
    | 承诺**没变** | 只是把旧 `intent_pack` 合并过来（用户没重新确认方向） | **保持原绑定**（不洗白旧承诺） |
    | 承诺**变了** | 用户**本轮确实重新确认**了创作方向 | 绑定到**当前任务** |

    ⚠️ 没有这个区分会两头出错：
    - 一律不覆盖 ⇒ 用户在新任务里重新确认方向后**永远进不去 Writer**；
    - 一律覆盖 ⇒ 旧承诺被新任务「洗白」⇒ 失去防护意义。
    """
    old = old_pack if isinstance(old_pack, dict) else {}
    new = new_pack if isinstance(new_pack, dict) else {}
    for key in ("confirmed_title", "confirmed_angle"):
        if str(new.get(key) or "").strip() != str(old.get(key) or "").strip():
            return True
    return False


def _dump_nested(patch: Dict[str, Any]) -> Dict[str, Any]:
    if "research_brief" in patch and patch["research_brief"] is not None:
        brief = patch["research_brief"]
        patch["research_brief"] = (
            brief if isinstance(brief, dict) else brief.model_dump(mode="json")
        )
    if "material_refs" in patch and patch["material_refs"] is not None:
        mr = patch["material_refs"]
        patch["material_refs"] = _dump_material_refs(mr)
    if "selected_opportunity" in patch and patch["selected_opportunity"] is not None:
        so = patch["selected_opportunity"]
        patch["selected_opportunity"] = so if isinstance(so, dict) else so.model_dump()
    if "intent_pack" in patch and patch["intent_pack"] is not None:
        ip = patch["intent_pack"]
        patch["intent_pack"] = ip if isinstance(ip, dict) else ip.model_dump(mode="json")
    if "append_message" in patch and patch["append_message"] is not None:
        am = patch["append_message"]
        patch["append_message"] = am if isinstance(am, dict) else am.model_dump()
    if "crawl_preview" in patch and patch["crawl_preview"] is not None:
        cp = patch["crawl_preview"]
        patch["crawl_preview"] = cp if isinstance(cp, dict) else cp.model_dump()
    return patch


@router.post("/research-sessions", response_model=ResearchSessionRecord)
async def create_research_session(
    request: ResearchSessionCreateRequest,
) -> ResearchSessionRecord:
    # ⚠️ 服务端校验研究路径（前端不得自推断）—— 非法值 ⇒ 422。
    try:
        rec = session_store.create_session(
            user_goal_raw=request.user_goal_raw,
            account_id=request.account_id,
            research_path=request.research_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ResearchSessionRecord.model_validate(rec)


@router.post("/research-sessions/insight", response_model=ResearchSessionRecord)
async def create_insight_research_session(
    request: ResearchSessionCreateRequest,
) -> ResearchSessionRecord:
    """创建**洞察路径**研究会话。

    ## 为什么单独一个端点

    - 路径**强制**为 `insight`（前端传什么都不影响）。
    - 创作路径**不受**此端点影响（仍走 `/research-sessions`）。
    """
    try:
        rec = session_store.create_session(
            user_goal_raw=request.user_goal_raw,
            # ⚠️ **P4**：洞察路径**不落** `account_id` ——
            #    账号定位是**创作语义**（`intent_analyzer` 会把它当账号画像注入
            #    brief）⇒ 洞察结果会被「这个账号该写什么」污染（同决策 6）。
            #    ⇒ 服务端直接忽略前端传的 `account_id`（前端自律不可靠）。
            account_id=None,
            # ⚠️ 强制 `insight`（前端传什么都不影响）
            research_path="insight",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ResearchSessionRecord.model_validate(rec)


@router.get("/research-sessions/{session_id}", response_model=ResearchSessionRecord)
async def get_research_session(session_id: str) -> ResearchSessionRecord:
    rec = _session_or_404(session_id)
    heal = session_store.heal_patch_for_session(rec)
    if heal:
        rec = session_store.patch_session(session_id, heal)
    return ResearchSessionRecord.model_validate(rec)


@router.delete(
    "/research-sessions/{session_id}",
    response_model=ResearchSessionDeleteResponse,
    summary="删除研究会话并终止关联采集",
)
async def delete_research_session(session_id: str) -> ResearchSessionDeleteResponse:
    rec = _session_or_404(session_id)
    run_ids: List[str] = []
    seen = set()
    for rid in list(rec.get("run_ids") or []) + [rec.get("active_run_id")]:
        s = str(rid or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        run_ids.append(s)
    cancelled: List[str] = []
    for rid in run_ids:
        if cancel_run(rid, reason="会话已删除，采集已终止"):
            cancelled.append(rid)
    try:
        session_store.delete_session(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ResearchSessionDeleteResponse(
        ok=True,
        research_session_id=session_id,
        cancelled_run_ids=cancelled,
    )


@router.patch("/research-sessions/{session_id}", response_model=ResearchSessionRecord)
async def patch_research_session(
    session_id: str,
    request: ResearchSessionPatchRequest,
) -> ResearchSessionRecord:
    _session_or_404(session_id)
    patch = _dump_nested(request.model_dump(exclude_unset=True))
    # ⚠️ S5：用户选择的写入**必须**校验绑定当前研究结果指纹。
    #    不等 → 400（防止把旧选择的指纹改掉后蒙混过关）。
    if "research_findings_selection" in patch and patch["research_findings_selection"]:
        from app.services.research import research_read_service

        try:
            research_read_service.save_selection(
                session_id, request.research_findings_selection
            )
        except ValueError as e:
            # S6：五项校验（版本 / 重算指纹 / 指纹一致 / fresh / finding 成员）
            # 任一不过 → **不保存任何选择**（不部分成功）。
            # ⚠️ 状态码按 API 契约区分：
            #    · 409 = 结果版本冲突 / 新鲜度不符（重试有意义）
            #    · 422 = finding_id 不属于当前结果（请求内容本身不合法）
            code = str(e)
            if code == "unknown_finding_id":
                raise HTTPException(status_code=422, detail=code)
            if code == "result_version_conflict":
                raise HTTPException(status_code=409, detail=code)
            raise HTTPException(status_code=400, detail=code)
        # ⚠️ 用户选择走独立通道 —— **不**混入通用 patch
        #    （通用 patch 无法保证「只写选择、不碰 research_topics」的语义）
        patch.pop("research_findings_selection", None)
    try:
        rec = session_store.patch_session(session_id, patch)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ResearchSessionRecord.model_validate(rec)


@router.post(
    "/research-sessions/{session_id}/messages",
    response_model=ResearchSessionRecord,
)
async def append_research_session_message(
    session_id: str,
    message: ResearchSessionMessage,
) -> ResearchSessionRecord:
    _session_or_404(session_id)
    try:
        rec = session_store.append_message(session_id, message.model_dump())
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")
    return ResearchSessionRecord.model_validate(rec)


class SyncRunMaterialsRequest(BaseModel):
    run_id: str = Field(..., min_length=8)
    merge: bool = True
    crawl_phase: str = Field(
        "exploratory",
        description="exploratory=摸底样本；targeted=定向弹药",
    )


class SyncRunMaterialsResponse(BaseModel):
    session: ResearchSessionRecord
    items: List[NoteItem] = Field(default_factory=list)
    note_ids: List[str] = Field(default_factory=list)
    reading_cards: List[Dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None


class ReadingCardsResponse(BaseModel):
    reading_cards: List[Dict[str, Any]] = Field(default_factory=list)
    run_ids: List[str] = Field(default_factory=list)
    error: Optional[str] = None


class DiscoveryBriefRequest(BaseModel):
    run_id: str = Field(..., min_length=8)


class DiscoveryBriefResponse(BaseModel):
    assistant_reply: str = ""
    run_id: str = ""
    note_count: int = 0
    error: Optional[str] = None
    # ── S8 批次 4.5 · M2-e：结构化方向候选（可点卡片的数据源）──────────
    # ⚠️ 解析失败 ⇒ 空列表（**不影响** assistant_reply）
    direction_candidates: List[Dict[str, Any]] = Field(default_factory=list)


class SelectDirectionRequest(BaseModel):
    """点选方向卡（M2-e）。

    ⚠️ 只接受**方向卡上出现过的候选**（服务端从**已落盘**的候选里按标题匹配）
    —— 客户端**不得**直接写任意 `confirmed_title`。
    """

    # ⚠️ **可选**：第一轮采集完成后 `active_run_id` 已被清空，
    #    方向卡此时仍在展示 ⇒ 前端可能拿不到 run_id。
    #    ⚠️ 安全不依赖 run_id —— 候选校验读的是**已落盘**的候选（按标题匹配）。
    run_id: str = Field("", max_length=64)
    title: str = Field("", max_length=60)
    # ⚠️ 「使用我自己的方向」⇒ 用户自述方向（不走候选校验）
    custom_direction: Optional[str] = Field(None, max_length=200)


# ── S8 批次 2：用户授权 ──────────────────────────────────────────────────


def _record_authorized_run(session_id: str, run_id: str) -> None:
    """把「本次授权对应的 run」记到 session 的授权记录上。

    ⚠️ 这是「本次授权的采集是否已完成、能否复用」的**唯一**可靠依据。
    ⚠️ **不得**用 `material_refs.run_ids` 里的任意 run 代替 ——
    那是累积去重的**历史**列表。

    ⚠️ **S8 批次 2 修正**：同时记录 run 的**归属任务**
    （`authorized_run_task_id` = 当前 session 的任务身份）。
    没有归属 ⇒ 复用时一律不放行（见 `research_authorization.run_belongs_to_task`）。
    """
    rid = str(run_id or "").strip()
    if not rid:
        return
    try:
        from app.services.research import research_authorization as auth_mod
        from app.services.research import session_store

        sess = session_store.load_session(session_id) or {}
        auth = auth_mod.read_authorization(sess)
        auth[auth_mod.AUTH_RUN_FIELD] = rid
        # ⚠️ 归属 = 当前 session 的任务身份（不是请求里的 task_id ——
        #    授权端点已经保证它一致了）
        auth[auth_mod.AUTH_RUN_OWNER_FIELD] = str(
            sess.get(auth_mod.TASK_ID_FIELD) or ""
        ).strip()
        session_store.patch_session(session_id, {auth_mod.AUTH_FIELD: auth})
    except Exception:  # noqa: BLE001
        pass


@router.post(
    "/research-sessions/{session_id}/research-authorization",
    summary="授予研究授权（用户真实动作产生；绑定本次任务与对应 run）",
)
async def grant_research_authorization(
    session_id: str,
    request: Optional[ResearchAuthorizationRequest] = None,
) -> ResearchSessionRecord:
    """记录「用户已授权本次研究」。

    ⚠️ **授权只能由用户动作产生** —— `research_brief.status == "ready"`
    **不是**授权（它产生于 preview 请求，严格早于用户点「开始找参考笔记」）。

    ⚠️ 本端点**不判定** `material_mode` —— 后端是唯一判定者。
    ⚠️ 本端点**不启动采集** —— 采集由用户点「开始找参考笔记」触发。
    """
    _session_or_404(session_id)
    from app.services.research import research_authorization as auth_mod
    from app.services.research import session_store

    payload = request or ResearchAuthorizationRequest()
    sess = session_store.load_session(session_id) or {}
    task_id = str(payload.task_id or "").strip() or auth_mod.new_task_id()

    # ⚠️ **S8 批次 2 修正：run 不得跨任务继承**
    #
    #   产品决定（重新授权 = 新任务）：
    #   · 同一任务重试            ⇒ 保留原 task_id 与原 run_id（防重复采集）
    #   · 同一授权内前端→后端接力 ⇒ 复用本次授权的 run
    #   · **用户重新授权（新 task_id）⇒ 不得继承旧任务的 authorized_run_id**
    #
    #   否则：`new_crawl` 的新授权会带着旧 run 进来 ⇒ 后端判定
    #   「本次授权的采集已完成」⇒ 复用旧 run ⇒ **本次授权要求的新采集从未发生**。
    #
    #   ⚠️ **判据要精确**，否则会误伤合法路径：
    #   · 「开始找参考笔记」流程是**先建 run、后授权**，
    #     且携带的是**刚创建的新 run**（session 上还没有任何授权记录）⇒ 必须放行。
    #   · 只有「**带着旧 run + 新 task_id**」才是非法继承 ⇒ 才丢弃。
    incoming_run_id = str(payload.authorized_run_id or "").strip()
    prev_auth = auth_mod.read_authorization(sess)
    prev_run = str(prev_auth.get(auth_mod.AUTH_RUN_FIELD) or "").strip()
    prev_task = str(prev_auth.get("task_id") or "").strip()
    if (
        incoming_run_id
        and prev_run
        and incoming_run_id == prev_run
        and prev_task
        and prev_task != task_id
    ):
        # ⚠️ 非法继承：旧 run + 新任务 ⇒ 丢弃 run 关联
        incoming_run_id = ""

    auth = auth_mod.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=incoming_run_id,
        source=str(payload.source or "user_action").strip(),
    )
    try:
        rec = session_store.patch_session(
            session_id,
            {
                auth_mod.AUTH_FIELD: auth,
                auth_mod.TASK_ID_FIELD: task_id,
            },
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")
    return ResearchSessionRecord.model_validate(rec)


def _session_run_ids(sess: dict) -> List[str]:
    out: List[str] = []
    seen = set()
    refs = sess.get("material_refs") or {}
    for x in list(refs.get("run_ids") or []):
        s = str(x or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    r0 = str(refs.get("run_id") or "").strip()
    if r0 and r0 not in seen:
        seen.add(r0)
        out.append(r0)
    for x in list(sess.get("run_ids") or []):
        s = str(x or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


@router.post(
    "/research-sessions/{session_id}/sync-run-materials",
    response_model=SyncRunMaterialsResponse,
)
async def sync_run_materials(
    session_id: str,
    request: SyncRunMaterialsRequest,
) -> SyncRunMaterialsResponse:
    """从指定 run 的 result 构建稳定 note_ids，合并进 session.material_refs。"""
    _session_or_404(session_id)
    phase = request.crawl_phase if request.crawl_phase in ("exploratory", "targeted") else "exploratory"
    refs, annotated, err = handoff_store.build_refs_from_run_result(request.run_id)
    if err:
        return SyncRunMaterialsResponse(
            session=ResearchSessionRecord.model_validate(
                session_store.load_session(session_id)
            ),
            items=[],
            note_ids=[],
            reading_cards=[],
            error=err,
        )
    # 按本轮 phase 覆写 notes 默认标记
    selected_default = phase == "targeted"
    refs["notes"] = [
        {
            "note_id": nid,
            "crawl_phase": phase,
            "selected_for_writing": selected_default,
            "run_id": request.run_id,
        }
        for nid in (refs.get("note_ids") or [])
    ]
    sess = session_store.load_session(session_id) or {}
    if request.merge:
        merged = handoff_store.merge_material_refs(
            sess.get("material_refs"), refs, crawl_phase=phase
        )
    else:
        merged = refs
    # ── 模块 C · P4 · A2：**按研究路径分流阶段状态** ──────────────────
    # ⚠️ 洞察路径 ⇒ 写 `materials_ready`（**已有枚举值**）。
    #    ⛔ **不写** `sample_ready`（那是创作「研讨态」，洞察无此语义）。
    # ⚠️ 创作路径 ⇒ 行为**完全不变**（仍按 phase 写
    #    `evidence_ready` / `sample_ready`）。
    _path = str(sess.get("research_path") or "creation").strip().lower() or "creation"
    next_stage = "evidence_ready" if phase == "targeted" else "sample_ready"
    if _path == "insight":
        next_stage = "materials_ready"
    rec = session_store.patch_session(
        session_id,
        {
            "append_run_id": request.run_id,
            "material_refs": merged,
            "stage": next_stage,
            # 材料已同步：清掉活动 run，避免 restore 误以为仍在采集
            "active_run_id": None,
            # ── S8 批次 4.5 · M2-g：「第一轮」标记 ────────────────────────
            # ⚠️ **打在这里**（后端权威点）：摸底采集完成 = 第一轮。
            # ⚠️ 定向采集完成 ⇒ 清标记 ⇒ 不再是第一轮。
            # ⇒ 守卫（`creation_commit.is_first_round`）只读这一个字段。
            # ⚠️ 模块 C · P4：洞察**不写** `first_round`（创作轮次语义）。
            **({"first_round": phase != "targeted"} if _path != "insight" else {}),
        },
    )
    items = [handoff_store._dict_to_note_item(x) for x in annotated]
    try:
        import asyncio

        from app.services.research.sample_cards import enrich_comment_snapshots_for_items

        await asyncio.to_thread(enrich_comment_snapshots_for_items, annotated)
    except Exception:
        pass
    from app.services.research.sample_cards import build_reading_cards_for_run

    reading_cards, _card_err = build_reading_cards_for_run(request.run_id)
    return SyncRunMaterialsResponse(
        session=ResearchSessionRecord.model_validate(rec),
        items=items,
        note_ids=list(refs.get("note_ids") or []),
        reading_cards=reading_cards,
        error=None,
    )


class ResearchTopicsResponse(BaseModel):
    """研究综合响应。

    `status` 取值：
    - `done` —— 研究完成（`research_topics` 有值）
    - `running` —— 采集仍在进行（`run_id` 有值；**不是失败**）
    - `needs_clarification` —— 需用户补充（`clarifying_question` 有值；**未采集、未分析、未综合**）
    - `empty` —— 没有可用材料
    - `failed` —— 失败（`error` 有值）

    ⚠️ **S8 批次 3**：`supplement` 字段承载「待确认的补采建议」
    （`status="done"` 且 `supplement` 非空时，表示**证据不足、建议补采**，
    此时**尚未**采集 —— 需用户确认后再次调用才补采）。
    """

    status: str
    run_id: Optional[str] = None
    research_topics: Optional[Dict[str, Any]] = None
    clarifying_question: Optional[str] = None
    supplement: Optional[Dict[str, Any]] = None
    agent_trace: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


@router.post(
    "/research-sessions/{session_id}/research-topics",
    response_model=ResearchTopicsResponse,
    summary="选题研究综合（后端统一调度：按 material_mode 分流，调用一次综合器）",
)
async def run_research_topics(
    session_id: str,
    request: Optional[ResearchTopicsRequest] = None,
) -> ResearchTopicsResponse:
    """执行一次选题研究。

    ⚠️ **后端唯一调度点**：路径由 `ResearchBrief.material_mode` 决定
    （`reuse` / `new_crawl` / `reuse_then_supplement`；缺省等价 `new_crawl`）。
    前端**不**按材料数量分流。

    ⚠️ `needs_clarification` 时：**不采集、不评论分析、不综合、不虚构结果**。

    ⚠️ **S8 批次 2**：本端点**只接受任务身份与授权对应的 run**，
    **不接收** `material_mode` —— 后端是唯一判定者。
    """
    _session_or_404(session_id)
    from app.services.research import research_topics_service

    payload = request or ResearchTopicsRequest()
    # ⚠️ 前端回传了本次授权对应的 run ⇒ 记录到授权上，
    #    后端据此判断「本次授权的采集是否已完成、能否复用」。
    if payload.authorized_run_id:
        _record_authorized_run(session_id, payload.authorized_run_id)

    out = await research_topics_service.run_research(
        session_id,
        task_id=payload.task_id,
        supplement_confirmed=bool(payload.supplement_confirmed),
        supplement_result_version=str(payload.supplement_result_version or ""),
    )
    return ResearchTopicsResponse(
        status=str(out.get("status") or "failed"),
        run_id=out.get("run_id"),
        research_topics=out.get("research_topics"),
        clarifying_question=out.get("clarifying_question"),
        supplement=out.get("supplement"),
        agent_trace=out.get("agent_trace"),
        error=out.get("error"),
    )


@router.get(
    "/research-sessions/{session_id}/research-topics",
    response_model=ResearchTopicsReadResponse,
    summary="读取研究结果（面向用户的语义层：发现 / 依据 / 反例 / 局限）",
)
async def get_research_topics(session_id: str) -> ResearchTopicsReadResponse:
    """读取研究结果。

    ⚠️ 与 `POST .../research-topics`（S4 触发研究）**职责不同**：
    本端点**只读**，不触发任何采集 / 分析 / 综合。

    ⚠️ **不返回** `agent_trace`、输入指纹、`claims_coverage_*` 等内部状态。
    """
    _session_or_404(session_id)
    from app.services.research import research_read_service

    return research_read_service.read_research_topics(session_id)


# ── 模块 C · P2 · 2.8：洞察研究端点（**独立于**创作研究）─────────────────


class InsightResearchResponse(BaseModel):
    """洞察研究触发结果。"""

    status: str = "failed"
    run_id: Optional[str] = None
    error: Optional[str] = None
    agent_trace: Optional[Dict[str, Any]] = None
    # ── 一个会话只生成一份新报告 ────────────────────────────────────────
    # ⚠️ `status == "already_reported"` ⇒ 本会话的报告已存在：
    #    本次**没有**采集、**没有**调用 LLM，`report_run_id` 指向那份报告。
    #    会话不结束，后续聊天仍可围绕它展开。
    report_run_id: Optional[str] = None
    message: Optional[str] = None


@router.post(
    "/research-sessions/{session_id}/insight-research",
    response_model=InsightResearchResponse,
    summary="洞察研究（模块 C：用户与内容洞察）",
)
async def run_insight_research_endpoint(
    session_id: str,
    from_stage: str = Query(
        "",
        max_length=32,
        description="从哪一阶段重跑：materials|a_layer|b_layer|c_layer|report_layer（空=全流程）",
    ),
) -> InsightResearchResponse:
    """执行一次**洞察研究**。

    ## ⚠️ 与 `POST .../research-topics` 的隔离

    | 项 | 创作研究 | 洞察研究 |
    |---|---|---|
    | 结果字段 | `research_topics` | ⛔ **`report_layer.json`** + `report_run_id`（独立） |
    | 下一步语义 | 「可基于此方向进入创作」 | 「还想了解什么」 |
    | 路径校验 | — | **必须是 `research_path == "insight"`** |

    ⚠️ **创作会话调本端点 ⇒ 422**（服务端强制，不是前端自觉）。

    ## `from_stage`（阶段重试）

    指定后复用上游有效检查点，只重跑该阶段及其下游。并发调用同一会话
    ⇒ 返回 `status="busy"`（不排队、不覆盖）。
    """
    sess = _session_or_404(session_id)
    from app.services.research import insight_research_service

    try:
        insight_research_service.assert_insight_session(sess)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        out = await insight_research_service.run_insight_research(
            session_id, from_stage=(from_stage or None)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return InsightResearchResponse(
        status=str(out.get("status") or "failed"),
        run_id=out.get("run_id"),
        error=out.get("error"),
        agent_trace=out.get("agent_trace"),
        report_run_id=out.get("report_run_id"),
        message=out.get("message"),
    )


@router.get(
    "/research-sessions/{session_id}/research-report",
    summary="读取新研究报告 report_layer（只读）",
)
async def get_research_report(
    session_id: str,
    run_id: str = Query("", max_length=64),
) -> Dict[str, Any]:
    """读取**新**研究报告（`report_layer.json` 渲染视图，**只读**）。

    ⚠️ 这是洞察报告的**唯一**读取端点；旧 `exploration_report` 容器已退出，
    本端点不读取它，也不回退到它。

    ⚠️ 报告归属以会话的 `report_run_id` 为准；`run_id` 可选，仅用于**校验**
    （必须是本会话的 run），不提供切换能力。

    ⚠️ 只读本 Session 选定 run 的目录；报告缺失 ⇒ `available=false`，
    **不** fallback 到其它 run 或实验目录。
    """
    sess = _session_or_404(session_id)
    from app.services.research import insight_research_service, insight_report_read

    try:
        insight_research_service.assert_insight_session(sess)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return insight_report_read.build_report_view_for_session(sess, run_id)


@router.get(
    "/research-sessions/{session_id}/insight-progress",
    summary="读取洞察管道阶段进度（只读，供前端轮询）",
)
async def get_insight_progress(session_id: str) -> Dict[str, Any]:
    """读取洞察管道的五阶段进度（**只读**）。

    ⚠️ 数据来源是 run 记录里的 `pipeline` 子对象（由编排层在每阶段边界写入），
    以及磁盘上真实存在的各层产物。**不推测、不按时间估算百分比。**

    ⚠️ 与 `status` / `stage` 无关：那是采集任务的语义，本端点不读也不改。
    """
    sess = _session_or_404(session_id)
    from app.services.research import insight_research_service, insight_checkpoint

    try:
        insight_research_service.assert_insight_session(sess)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    run_id = str(sess.get("active_run_id") or sess.get("report_run_id") or "").strip()
    if not run_id:
        runs = sess.get("run_ids") or []
        run_id = str(runs[-1]) if runs else ""

    pipe = insight_checkpoint.read_pipeline(run_id) if run_id else {}
    from app.services.research.run_store import run_dir

    artifacts = {
        name: (run_dir(run_id) / name).is_file()
        for name in insight_checkpoint.ARTIFACTS.values()
    } if run_id else {}

    return {
        "run_id": run_id,
        "stage_order": list(insight_checkpoint.STAGES),
        "pipeline": pipe,
        "artifacts": artifacts,
    }


# ── 模块 C · P4：洞察多轮对话 ────────────────────────────────────────────


class InsightChatRequest(BaseModel):
    """洞察聊天请求。

    ⚠️ **刻意不含** `intent_pack` / `selected_opportunity` 等创作字段 ——
    洞察对话**不接受**创作语义的写入请求。
    """

    message: str = Field(..., min_length=1)
    conversation_context: Optional[str] = None


class InsightChatResponse(BaseModel):
    """洞察聊天响应。

    ⚠️ **刻意不含** `intent_pack` / `selected_opportunity` ——
    洞察对话**不产出**创作方向（与 `MaterialChatResponse` 的关键差异）。
    """

    assistant_reply: str
    session: ResearchSessionRecord
    need_supplement: bool = False
    supplement_keywords: List[str] = Field(default_factory=list)
    supplement_reason: str = ""


@router.post(
    "/research-sessions/{session_id}/insight-chat",
    response_model=InsightChatResponse,
    summary="洞察多轮对话（围绕洞察报告与证据）",
)
async def insight_chat(
    session_id: str,
    request: InsightChatRequest,
) -> InsightChatResponse:
    """执行一轮**洞察对话**。

    ## ⚠️ 与 `POST .../material-chat` 的隔离

    | 项 | 创作 `material-chat` | 洞察 `insight-chat` |
    |---|---|---|
    | 读的结果容器 | `research_topics` | **`report_layer.json`**（经 `report_run_id`） |
    | 产出的方向 | `intent_pack.confirmed_title/angle` | ⛔ **无** |
    | 补采建议字段 | `research_supplement` + `intent_pack.targeted_keywords` | **`insight_supplement`** |
    | 路径校验 | — | **必须是 `research_path == "insight"`** |

    ⚠️ **创作会话调本端点 ⇒ 422**（服务端强制，不是前端自觉）。
    """
    sess = _session_or_404(session_id)

    # ⚠️ **路径守卫**：创作会话不得走洞察对话（服务端强制）。
    from app.services.research import insight_research_service

    try:
        insight_research_service.assert_insight_session(sess)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    msg = (request.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="message required")

    # ── 1. 先落用户消息 ────────────────────────────────────────────────
    try:
        session_store.append_message(
            session_id,
            {
                "role": "user",
                "content": msg,
                "kind": "chat",
                "action": "insight_chat",
            },
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")

    sess = session_store.load_session(session_id) or sess

    # ── 2. 跑一轮对话（只读洞察报告与材料）──────────────────────────────
    from app.services.research import insight_chat_service

    try:
        result = insight_chat_service.run_insight_chat(
            session=sess,
            user_message=msg,
            conversation_context=request.conversation_context,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ── 3. 落盘：**只写** messages ─────────────────────────────────────
    # ⚠️ `patch_session` 另有**跨路径写入守卫**（洞察会话写创作字段一律被忽略）。
    # ⚠️ 模块 C · P4 · A6：**不写** `insight_supplement`。
    #    理由：补采执行链路**尚不存在** ⇒ 写一个 `status=pending` 的任务状态
    #    会让用户以为「补采已提交」，而实际上**全仓无消费方**。
    #    ⇒ 第一版**不落盘**任何补采任务状态。
    #    ⚠️ 字段 `insight_supplement` **保留在 schema 里**（未来扩展用），
    #    但**本轮不写**；前端也不展示任何相关 UI。
    patch: Dict[str, Any] = {
        "append_message": {
            "role": "assistant",
            "content": result.assistant_reply,
            "kind": "chat",
            "action": "insight_chat",
        },
    }
    supplement_keywords = [str(x) for x in (result.supplement_keywords or []) if str(x).strip()]

    try:
        rec = session_store.patch_session(session_id, patch)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")

    return InsightChatResponse(
        assistant_reply=result.assistant_reply,
        session=ResearchSessionRecord.model_validate(rec),
        need_supplement=bool(result.need_supplement),
        supplement_keywords=supplement_keywords,
        supplement_reason=str(result.supplement_reason or "").strip(),
    )


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@router.get(
    "/research-sessions/{session_id}/research-status",
    response_model=ResearchStatusResponse,
    summary="读取研究状态（只依赖 Session + Run 的可靠持久化数据）",
)
async def get_research_status(session_id: str) -> ResearchStatusResponse:
    """读取研究状态。

    ⚠️ **不依赖** `agent_trace` —— 它是 best-effort 诊断产物，
    写入失败不影响研究，不能作为状态来源。

    ⚠️ 无法可靠判定的情形返回 `status="unknown"` +
    `status_confidence` + `capability_note`（**如实披露能力边界**）。
    """
    _session_or_404(session_id)
    from app.services.research import research_read_service

    return research_read_service.read_research_status(session_id)


@router.get(
    "/research-sessions/{session_id}/evidence/{finding_id}/{locator}",
    response_model=EvidenceDrilldownResponse,
    summary="证据下钻：回到原始笔记或评论核实",
)
async def get_evidence_drilldown(
    session_id: str,
    finding_id: str,
    locator: str,
) -> EvidenceDrilldownResponse:
    """按 `finding_id` + `locator` 定位证据并返回原始材料。

    ## 闸门

    ① finding 必须属于当前 Session 的研究结果 → 否则 404
    ② locator 必须命中**该 finding 内**的证据 → 否则 404
       ⚠️ 服务端**重新计算** locator 并比对，不信任前端传值
    ③ note_id 必须属于本次研究的材料集合 → 否则 403
    ④ Bundle 不存在 / 摘录无法唯一定位 → `matched=false` + `reason`
       （**不伪造来源**）

    ⚠️ `body` 证据**只**匹配笔记正文，`comment` 证据**只**匹配评论原文 ——
    **不跨类型 fallback**。
    """
    _session_or_404(session_id)
    from app.services.research import research_read_service

    try:
        return research_read_service.drilldown_evidence(session_id, finding_id, locator)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except KeyError as e:
        detail = str(e).strip("'")
        # ⚠️ 洞察路径的旧报告已退出、新报告下钻尚未开发 ⇒ 明确「暂不支持」，
        #    不返回空结果，也不回退旧报告。
        if detail == "insight_evidence_drilldown_unsupported":
            raise HTTPException(
                status_code=404,
                detail="洞察报告的证据下钻暂不支持",
            )
        raise HTTPException(status_code=404, detail=detail)


@router.get(
    "/research-sessions/{session_id}/notes",
    response_model=ResearchNoteIndexResponse,
    summary="材料索引：当前研究材料的元信息列表（只读，不含正文）",
)
async def get_research_note_index(session_id: str) -> ResearchNoteIndexResponse:
    """列出当前 Session 的有效研究材料（**只读**）。

    ⚠️ 只返回**元信息**（标题 / 作者 / 互动数）——
    正文由 `GET .../notes/{note_id}` 按需加载。
    """
    _session_or_404(session_id)
    from app.services.research import research_read_service

    items = research_read_service.list_note_index(session_id)
    return ResearchNoteIndexResponse(items=items, count=len(items))


@router.get(
    "/research-sessions/{session_id}/notes/{note_id}",
    response_model=ResearchNoteDetail,
    summary="材料全文阅读：完整正文 + 本次采集到的评论（只读）",
)
async def get_research_note_detail(
    session_id: str,
    note_id: str,
) -> ResearchNoteDetail:
    """读取一篇研究材料的完整内容（正文 + 已采集评论）。

    ## 闸门

    ① `note_id` 必须属于**当前 Session 的有效研究材料集合** → 否则 **404**
       ⚠️ 不区分「不存在」与「不属于」—— 不泄露其他 Bundle 的存在性
    ② Bundle 不存在 → **404**

    ## 内容边界

    只返回阅读材料所需：完整正文 + 已采集评论 + 来源元信息。

    ⚠️ **不返回**内部分析对象（`comment_snapshot` / `body_analysis`）。
    ⚠️ 评论是**本次采集保存的子集**，**不是**平台全部评论。
    """
    _session_or_404(session_id)
    from app.services.research import research_read_service

    try:
        return research_read_service.read_note_detail(session_id, note_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e).strip("'"))


@router.patch(
    "/research-sessions/{session_id}/material-selection",
    response_model=MaterialSelectionResponse,
    summary="设置写稿选材集合（只改 selected_for_writing 标记，不动研究材料集合）",
)
async def patch_material_selection(
    session_id: str,
    body: MaterialSelectionRequest,
) -> MaterialSelectionResponse:
    """设置本次写稿的选材集合。

    ## 为什么需要专用接口

    `PATCH /research-sessions/{id}` 对 `material_refs` 是**整体替换**（无字段合并）——
    前端若只回传 `{notes: [...]}` 而漏掉 `note_ids` / `run_ids`，
    **研究材料集合会被清空** ⇒ 指纹变化 ⇒ 结果 stale ⇒ 后续 Handoff 报 409
    （S8 缺陷 001 的同款陷阱，只是入口不同）。

    ⇒ 选材操作必须由**后端**在锁内完成「读 → 校验 → 构造 → 原子写」。

    ## 行为

    - 请求体**只收** `selected_note_ids`
    - 提交的 ID 必须属于当前 `material_refs.note_ids` ⇒ 否则 **422**
      （不允许借选材操作添加新材料，历史 Finding 证据来源也不行）
    - 只更新 `notes[].selected_for_writing`；`note_ids` / `run_ids` / `run_id` **原样保留**
    - `selected_note_ids=[]` **合法**（= 取消全部勾选）⇒ 全部置 `False`，研究材料集合不变
      （此时创建 Handoff 会被 `no_material_selected` 拒绝）
    - ⚠️ 阶段三：勾选数量超过 `MAX_WRITING_MATERIALS`（=20）⇒ **422**
      `too_many_selected`，且 Session **零写入**（**不静默截断**）

    ## 响应

    只返回前端复选框交互必需的最小信息。
    ⚠️ **不返回研究指纹 / freshness / result_version** —— 内部实现信息；
    状态类信息继续走 `GET .../research-status`。
    """
    _session_or_404(session_id)
    from app.services.research import material_selection_service

    try:
        result = material_selection_service.update_material_selection(
            session_id, body.selected_note_ids
        )
    except material_selection_service.MaterialSelectionError as e:
        status = 404 if e.detail == "session_not_found" else 422
        raise HTTPException(status_code=status, detail=e.detail)
    return MaterialSelectionResponse(**result)


@router.get(
    "/research-sessions/{session_id}/reading-cards",
    response_model=ReadingCardsResponse,
    summary="按 run 全量只读组装阅读卡（不 enrich、不跟 retained note_ids）",
)
async def get_reading_cards(
    session_id: str,
    run_id: Optional[str] = None,
) -> ReadingCardsResponse:
    sess = _session_or_404(session_id)
    from app.services.research.discovery_brief_service import session_owns_run
    from app.services.research.sample_cards import (
        build_reading_cards_for_run,
        build_reading_cards_for_runs,
    )

    rid = str(run_id or "").strip()
    if rid:
        if not session_owns_run(sess, rid):
            raise HTTPException(status_code=400, detail="run_id 不属于当前研究会话")
        cards, err = build_reading_cards_for_run(rid)
        return ReadingCardsResponse(reading_cards=cards, run_ids=[rid], error=err)
    run_ids = _session_run_ids(sess)
    if not run_ids:
        return ReadingCardsResponse(reading_cards=[], run_ids=[], error=None)
    cards = build_reading_cards_for_runs(run_ids)
    return ReadingCardsResponse(reading_cards=cards, run_ids=run_ids, error=None)


@router.post(
    "/research-sessions/{session_id}/discovery-brief",
    response_model=DiscoveryBriefResponse,
    summary="摸底采后本轮内容发现（按 run 全量，单次 LLM）",
)
async def discovery_brief(
    session_id: str,
    request: DiscoveryBriefRequest,
) -> DiscoveryBriefResponse:
    import asyncio

    from app.services.research import discovery_brief_service

    sess = _session_or_404(session_id)
    rid = str(request.run_id or "").strip()
    reply, err, candidates = await asyncio.to_thread(
        discovery_brief_service.run_discovery_brief,
        session=sess,
        run_id=rid,
    )
    if err:
        raise HTTPException(status_code=400, detail=err)
    # note_count：本轮 run 卡数（只读，不 enrich）
    from app.services.research.sample_cards import build_reading_cards_for_run

    cards, _ = build_reading_cards_for_run(rid)
    # ⚠️ **M2-e**：候选**落盘** ⇒ 点选时**不再跑 LLM**（不新增 LLM 调用）
    if candidates:
        from app.services.research import session_store

        try:
            session_store.patch_session(
                session_id, {"direction_candidates": candidates}
            )
        except Exception:  # noqa: BLE001 —— 落盘失败不影响正文展示
            logger.warning("[research_session] 方向候选落盘失败（已忽略）")
    return DiscoveryBriefResponse(
        assistant_reply=reply or "",
        run_id=rid,
        note_count=len(cards),
        error=None,
        direction_candidates=list(candidates or []),
    )


@router.post(
    "/research-sessions/{session_id}/select-direction",
    response_model=ResearchSessionRecord,
    summary="点选方向卡（M2-e）：把用户选中的方向写成已确认创作方向",
)
async def select_direction(
    session_id: str,
    request: SelectDirectionRequest,
) -> ResearchSessionRecord:
    """M2-e：用户点选方向卡 ⇒ 方向承诺生效。

    ## ⚠️ 关键约束

    | 项 | 规则 |
    |---|---|
    | **不跑 LLM** | 候选在 discovery-brief 时**已落盘** ⇒ 点选时**只读落盘数据** ⇒ **不新增 LLM 调用** |
    | **候选校验** | `title` 必须命中**已落盘**的候选 ⇒ 客户端**不得**写入任意方向 |
    | **自定义方向** | `custom_direction` 非空 ⇒ 走「使用我自己的方向」，跳过候选匹配（用户自述） |
    | **Writer 门禁** | 确认方向**不**等于可以写稿 —— 写稿仍由 `is_write_ready` 判定（未确认方向时 Writer 不出现） |

    ## ⚠️ 副作用（与 `material_chat` 的写入路径**同源**）

    - `intent_pack.confirmed_title` / `confirmed_angle` ← 方向承诺
    - `intent_pack.creation_commit_task_id` ← 绑定当前任务（`fresh=True`）
    - `selected_opportunity` ← 供既有 UI 展示
    """
    sess = _session_or_404(session_id)
    rid = str(request.run_id or "").strip()
    custom = str(request.custom_direction or "").strip()
    title = str(request.title or "").strip()

    if not custom and not title:
        raise HTTPException(status_code=400, detail="title 或 custom_direction 必填其一")

    if not custom:
        # ⚠️ 候选校验：读**已落盘**的候选（不重跑 LLM）
        stored = sess.get("direction_candidates")
        stored = stored if isinstance(stored, list) else []
        matched = next(
            (
                c
                for c in stored
                if isinstance(c, dict) and str(c.get("title") or "") == title
            ),
            None,
        )
        if matched is None:
            raise HTTPException(
                status_code=400,
                detail="该方向不在本轮候选里，请重新选择",
            )
        chosen_title = str(matched.get("title") or "").strip()
        chosen_angle = str(matched.get("angle") or "").strip()
    else:
        # ⚠️ 「使用我自己的方向」⇒ 用户自述
        chosen_title = custom
        chosen_angle = ""

    from app.services.research import creation_commit as cc_mod
    from app.services.research import material_chat_service
    from app.services.research import research_authorization as auth_mod
    from app.services.research import session_store

    prev_pack = sess.get("intent_pack")
    prev_pack = prev_pack if isinstance(prev_pack, dict) else {}
    new_pack = dict(prev_pack)
    new_pack["confirmed_title"] = chosen_title
    if chosen_angle:
        new_pack["confirmed_angle"] = chosen_angle
    new_pack["source"] = "direction_card"
    # ⚠️ 方向承诺绑定到**当前任务**（`fresh=True` ⇒ 覆盖旧绑定）
    new_pack = cc_mod.bind_creation_commit_task(
        new_pack,
        task_id=auth_mod.current_task_id(sess),
        fresh=True,
    )

    patch: Dict[str, Any] = {"intent_pack": new_pack}
    selected = material_chat_service.intent_pack_to_selected_opportunity(new_pack)
    if selected:
        patch["selected_opportunity"] = selected
    patch["append_message"] = {
        "role": "assistant",
        "content": "方向已敲定：「%s」。接下来按这个方向定向采集素材。" % chosen_title,
        "kind": "chat",
        "action": "direction_selected",
        "run_id": rid or None,
    }

    rec = session_store.patch_session(session_id, patch)
    return ResearchSessionRecord.model_validate(rec)


@router.post(
    "/research-sessions/{session_id}/material-chat",
    response_model=MaterialChatResponse,
    summary="对着已有参考笔记研讨（理解层，非意图门禁）",
)
async def material_chat(
    session_id: str,
    request: MaterialChatRequest,
) -> MaterialChatResponse:
    sess = _session_or_404(session_id)
    heal = session_store.heal_patch_for_session(sess)
    if heal:
        sess = session_store.patch_session(session_id, heal)
    msg = (request.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="message required")

    # 先落用户消息
    try:
        session_store.append_message(
            session_id,
            {
                "role": "user",
                "content": msg,
                "kind": "chat",
                "action": "material_chat",
            },
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")

    sess = session_store.load_session(session_id) or sess
    result = material_chat_service.run_material_chat(
        session=sess,
        user_message=msg,
        conversation_context=request.conversation_context,
    )

    patch: Dict[str, Any] = {
        "append_message": {
            "role": "assistant",
            "content": result.assistant_reply,
            "kind": "chat",
            "action": "material_chat",
        },
    }
    merged_pack = None
    selected = None
    # ⚠️ **S8 批次 3 补充**：Agent 提议补采时，本轮**新增**的
    #    `targeted_keywords` **延后写入**（见 `merge_intent_pack` 说明）。
    #    ⇒ 提议阶段输入指纹不变 ⇒ 当前研究结果保持 fresh、
    #    已确认的 Findings 选择不被清空。
    #    ⚠️ **仅当本轮确实在提议补采时**才延后 ——
    #    其它场景（敲定方向等）的词照常写入，语义不变。
    proposed_kws = material_chat_service.proposed_supplement_keywords(result)
    defer_keywords = bool(proposed_kws)
    if result.intent_pack_patch is not None:
        merged_pack = material_chat_service.merge_intent_pack(
            sess.get("intent_pack"),
            result.intent_pack_patch,
            defer_targeted_keywords=defer_keywords,
        )
        merged_pack = material_chat_service.normalize_pack_kept_ids(merged_pack, sess)
        # ⚠️ **S8 批次 4 · 出口③**：把「创作承诺属于哪个任务」记到 `intent_pack`。
        #    ⚠️ **只在用户本轮确实确认了创作方向时**绑定 ——
        #    `confirmed_title` / `confirmed_angle` 非空才写。
        #    ⚠️ 这是**唯一**新增的绑定点；不新增状态体系、不新增 stage。
        #    ⚠️ `fresh` = 本轮**重新确认**了方向 ⇒ 覆盖旧绑定；
        #        否则**保持**旧绑定（旧承诺不被新任务「洗白」）。
        if _pack_has_creation_commit(merged_pack):
            from app.services.research import creation_commit as cc_mod
            from app.services.research import research_authorization as auth_mod

            merged_pack = cc_mod.bind_creation_commit_task(
                merged_pack,
                task_id=auth_mod.current_task_id(sess),
                fresh=_pack_commit_changed(sess.get("intent_pack"), merged_pack),
            )
        patch["intent_pack"] = merged_pack
        selected = material_chat_service.intent_pack_to_selected_opportunity(merged_pack or {})
        if selected:
            patch["selected_opportunity"] = selected
        kept = list((merged_pack or {}).get("kept_sample_note_ids") or [])
        if kept:
            patch["material_refs"] = material_chat_service.apply_kept_notes_to_refs(
                sess.get("material_refs"), kept
            )
        if (merged_pack or {}).get("ready_for_targeted_crawl"):
            patch["stage"] = "intent_ready"
        elif (merged_pack or {}).get("allow_write_with_samples"):
            patch["stage"] = "evidence_ready"

    # ⚠️ **S8 批次 3：代码级约束**（计划 §6.6 改动③）
    #
    # `need_supplement_crawl=true` ⇒ **必须**有可用的 `targeted_keywords`。
    # ⚠️ **不**只靠 Prompt 要求模型给词 —— Prompt 是建议，**代码才是约束**。
    # ⚠️ 缺词时**不得自行猜测**：把标志降为 false，前端据此不展示补采入口。
    #
    # ⚠️ 这里判的是**最终持久化**的那份 `intent_pack`
    #    （模型本轮的词 + session 已有的词合并后的结果）。
    if result.need_supplement_crawl:
        # ⚠️ **S8 批次 3 补充**：本轮提议补采时，词被**延后**写入
        #    （`defer_targeted_keywords`）⇒ 这里必须用**本轮提议的词**判定，
        #    而不是「合并后那份」（那份此刻不含本轮的新词）。
        final_pack = merged_pack or sess.get("intent_pack") or {}
        final_kws = (
            list(proposed_kws)
            if defer_keywords
            else [
                str(k).strip()
                for k in (final_pack.get("targeted_keywords") or [])
                if str(k).strip()
            ]
        )
        if not final_kws:
            result.need_supplement_crawl = False
            result.suggested_supplement_query = None

    # ── S8 批次 3 补充：局部证据缺口的待确认补采建议（**唯一创建路径**）──
    #
    # ⚠️ **这是本次修复唯一的建议创建入口** —— 只在 material-chat 轮次创建。
    #    `run_research()` 第 10 步**不**重复创建（那是「无 Findings 整体证据不足」
    #    的既有路径，保持不变）。
    #
    # ⚠️ **为什么在这里创建**：
    #    用户提「补这一条」的需求时**唯一**走的 API 就是 material-chat；
    #    若等到 `run_research()` 才创建，用户就必须**重跑一次完整研究**
    #    （含综合 LLM）才能拿到建议入口 —— 且重跑会覆盖旧 Findings。
    #
    # ⚠️ **本阶段只「记录建议」，绝不采集**（P3 / 确认前不采集）。
    if result.need_supplement_crawl and proposed_kws:
        from app.services.research import research_supplement as sup_mod
        from app.services.research import research_authorization as auth_mod

        cur_task_id = auth_mod.current_task_id(sess)
        cur_version = str(sess.get("research_topics_result_version") or "").strip()
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess,
            result_version=cur_version,
            task_id=cur_task_id,
            keywords=proposed_kws,
        )
        if ok:
            gap_note = str(result.suggested_supplement_query or "").strip()
            proposal = sup_mod.build_local_gap_proposal(
                keywords=proposed_kws,
                result_version=cur_version,
                task_id=cur_task_id,
                gap_note=gap_note,
            )
            patch[sup_mod.SUPPLEMENT_FIELD] = proposal
        else:
            # ⚠️ 条件不满足 ⇒ **不产生建议**（不静默降级成普通聊天）。
            #    前端据此不展示补采入口（避免展示一个执行不了的按钮）。
            logger.info(
                "[research_session] 局部缺口补采建议未建立: %s", reason
            )

    try:
        rec = session_store.patch_session(session_id, patch)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")

    pack_model = None
    if merged_pack:
        from app.models.schemas import IntentPack

        pack_model = IntentPack.model_validate(merged_pack)
    sel_model = None
    if selected:
        from app.models.schemas import SelectedOpportunityRef

        sel_model = SelectedOpportunityRef.model_validate(selected)

    return MaterialChatResponse(
        assistant_reply=result.assistant_reply,
        intent_pack=pack_model,
        selected_opportunity=sel_model,
        session=ResearchSessionRecord.model_validate(rec),
        need_supplement_crawl=bool(result.need_supplement_crawl),
        suggested_supplement_query=result.suggested_supplement_query,
    )


@router.post(
    "/research-sessions/{session_id}/external-research/assess-and-run",
    response_model=ExternalResearchAssessRunResponse,
    summary="外部事实核验：判断是否需要外部事实并必要时执行（不耦合 sync）",
)
async def assess_and_run_external_research(
    session_id: str,
    request: ExternalResearchAssessRunRequest,
) -> ExternalResearchAssessRunResponse:
    """材料同步成功后由前端单独调用。失败不回滚已 sync 的笔记。

    同指纹重复请求幂等命中，不重复消耗 LLM/联网预算。
    结果只写入 research_session，不写入 handoff。
    """
    import asyncio

    from app.services.research.external_research_session import (
        assess_and_run_for_session,
    )

    sess = _session_or_404(session_id)
    try:
        result = await asyncio.to_thread(
            assess_and_run_for_session,
            sess,
            force=bool(request.force),
            # ⚠️ **2026-12-02（成本优化）**：`assess_only=True` ⇒ 只判定不联网。
            run_research=not bool(request.assess_only),
        )
    except Exception as e:
        # 隔离失败：不破坏 session 材料；状态标 failed
        from datetime import datetime, timezone

        logger.exception(
            "external-research assess-and-run unexpected failure session_id=%s",
            session_id,
        )
        try:
            rec = session_store.patch_session(
                session_id,
                {
                    "external_research_status": "failed",
                    "external_research_updated_at": datetime.now(
                        timezone.utc
                    ).isoformat(timespec="seconds"),
                },
            )
        except Exception:
            rec = sess
        return ExternalResearchAssessRunResponse(
            session=ResearchSessionRecord.model_validate(rec),
            status="failed",
            decision=None,
            idempotent_hit=False,
            error=f"{type(e).__name__}: {e}",
        )

    patch = {
        "external_research_assessment": result.get("external_research_assessment"),
        "external_fact_block": result.get("external_fact_block"),
        "external_research_status": result.get("external_research_status"),
        "external_research_updated_at": result.get("external_research_updated_at"),
        "external_research_context_fingerprint": result.get(
            "external_research_context_fingerprint"
        ),
    }
    rec = session_store.patch_session(session_id, patch)
    assessment = result.get("external_research_assessment") or {}
    decision = None
    if isinstance(assessment, dict):
        decision = assessment.get("decision")
    return ExternalResearchAssessRunResponse(
        session=ResearchSessionRecord.model_validate(rec),
        status=str(result.get("external_research_status") or ""),
        decision=str(decision) if decision else None,
        idempotent_hit=bool(result.get("external_research_idempotent_hit")),
        error=result.get("external_research_error"),
    )


@router.post(
    "/research-sessions/{session_id}/handoff",
    response_model=CreationHandoffRecord,
)
async def create_session_handoff(
    session_id: str,
    request: CreationHandoffCreateRequest,
) -> CreationHandoffRecord:
    _session_or_404(session_id)
    try:
        rec = handoff_store.create_handoff_from_session(
            session_id,
            constraints=request.constraints,
            open_questions=request.open_questions,
            force_run_id=request.force_run_id,
            allow_fictional_experience=request.allow_fictional_experience,
            creator_experience=request.creator_experience,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="research session not found")
    except ValueError as e:
        # S7：与 PATCH 路由保持同一套错误码契约。
        #   · 409 = 研究结果版本冲突 / 新鲜度不符（刷新重选有意义）
        #   · 422 = accepted 的 finding_id 不属于当前结果（请求内容不合法）
        code = str(e)
        if code == "unknown_finding_id":
            raise HTTPException(status_code=422, detail=code)
        if code == "result_version_conflict":
            raise HTTPException(status_code=409, detail=code)
        # ⚠️ **S8 批次 4 · 出口③**：创作承诺**不属于当前任务** ⇒ 409。
        #    ⚠️ 用 409（而非 400）—— 用户**刷新并重新确认方向**后重试有意义。
        if code in ("no_current_creation_commitment", "no_creation_commitment"):
            raise HTTPException(status_code=409, detail=code)
        # ⚠️ **S8 批次 4.5 · M2-a**：写稿就绪门禁 ⇒ 409。
        #    ⚠️ 同样是 409 —— 用户**完成第二轮深挖**后重试有意义。
        if code in (
            "direction_not_selected",
            "deep_dive_pending",
            "deep_dive_stale_direction",
            "deep_dive_stale_task",
        ):
            raise HTTPException(status_code=409, detail=code)
        # ⚠️ 阶段三：写稿交接的材料数超限 ⇒ **422**。
        #   用户取消部分勾选后重试有意义 ⇒ 4xx（不是 5xx）。
        if code == "too_many_materials":
            raise HTTPException(status_code=422, detail=code)
        raise HTTPException(status_code=400, detail=code)
    return CreationHandoffRecord.model_validate(rec)


@router.get(
    "/creation-handoffs/{handoff_id}",
    response_model=CreationHandoffResolveResponse,
)
async def get_creation_handoff(handoff_id: str) -> CreationHandoffResolveResponse:
    if not handoff_store.is_valid_handoff_id(handoff_id):
        raise HTTPException(status_code=400, detail="invalid handoff_id")
    rec, items, err = handoff_store.resolve_handoff_materials(handoff_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="creation handoff not found")
    rec = dict(rec)
    rec["evidence_resolve_ok"] = err is None and bool(items)
    rec["evidence_item_count"] = len(items) if err is None else 0
    rec["evidence_resolve_error"] = err
    return CreationHandoffResolveResponse(
        handoff=CreationHandoffRecord.model_validate(rec),
        items=items,
        resolve_ok=err is None and bool(items),
        resolve_error=err,
    )
