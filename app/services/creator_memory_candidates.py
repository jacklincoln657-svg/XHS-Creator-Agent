"""CreatorMemory 候选生成（从实验 / 需求 / 创作者录入 → candidate）。

账号身份追溯（补充要求 A）
--------------------------
从实验生成候选时，**必须**沿下列链路追溯真实来源账号：

    CreationExperiment
        ↓ analysis_id
    ModuleBAnalysisRun
        ↓ dataset_id
    AccountPerformanceDataset
        ↓ account_role ∈ {own, simulated}
    account_user_id
        ↓
    owner_account_key

**任何一环无法验证都拒绝写入。** 不接受调用方直接传入的
`owner_account_key` 作为身份验证依据 —— 它只用于与追溯结果**比对**。

`account_role == "own"` 的判定规则**完全不变**；
`account_role == "simulated"` 走独立分支（见 `creator_memory_account`），
两者落在互不相交的 `own_*` / `sim_*` 键命名空间里。
`demo_account` / `external_public` 一律拒绝。

证据纪律
--------
写入前**重跑** `verify_evidence_list()`；并用
`is_synthetic_metric()` 与 `"SYNTHETIC" in source.upper()` 双重拦截，
模拟数据不得进入长期记忆的证据链。

断言强度
--------
实验结论为 `effective` 的一次人工评估 → `assertion_level = "assessed"`。
**不得**直接产生 `established`（升级判定见 creator_memory_review）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from app.models.creator_memory import (
    AssertionLevel,
    CreatorMemoryEntry,
    MemoryScopeLevel,
    MemorySource,
    MemorySourceKind,
)
from app.models.module_b_analysis import ExperienceCandidate
from app.models.module_b_experiment import CreationExperiment, ObservedValue
from app.services.creator_memory_account import (
    resolve_owner_account_key_from_dataset,
)
from app.services.creator_memory_store import new_memory_id, save_entry

# 可作为候选来源的实验结论
EFFECTIVE_CONCLUSION = "effective"


class CandidateError(ValueError):
    """候选生成失败（账号隔离 / 证据不通过 / 状态不符等）。"""


def _is_synthetic_source(source: str) -> bool:
    return "SYNTHETIC" in (source or "").upper()


def _evidence_has_synthetic(refs) -> bool:
    return any(_is_synthetic_source(getattr(r, "source", "") or "") for r in refs or [])


def _observed_has_synthetic(values: List[ObservedValue]) -> bool:
    return any(bool(getattr(v, "is_synthetic", False)) for v in values or [])


def trace_experiment_owner_key(
    exp: CreationExperiment,
) -> Tuple[str, str]:
    """沿 Experiment → AnalysisRun → Dataset 追溯 owner_account_key。

    交叉校验（任一不通过即拒绝）：
    - `experiment.analysis_id` 与 AnalysisRun 一致（由 id 匹配保证）
    - `experiment.dataset_id` 与 AnalysisRun.dataset_id **一致**
    - `experiment.account_role` 与 AnalysisRun / Dataset 的 role **一致**
    - `experiment.account_user_id` 与 Dataset 的 uid **一致**
      （旧实验缺该字段时才跳过此条，仍走原链路追溯）

    返回 `(owner_account_key, reason)`；失败时键为空串。
    """
    if exp is None:
        return "", "实验不存在"

    analysis_id = (exp.analysis_id or "").strip()
    if not analysis_id:
        return "", "实验缺少 analysis_id，无法追溯账号身份"

    try:
        from app.services.module_b_analysis_store import load_analysis

        run = load_analysis(analysis_id)
    except Exception as e:
        return "", f"分析记录载入失败：{type(e).__name__}"
    if run is None:
        return "", f"分析记录不存在：{analysis_id}"

    dataset_id = (run.dataset_id or "").strip()
    if not dataset_id:
        return "", f"分析记录缺少 dataset_id：{analysis_id}"

    # 实验记录的 dataset_id 必须与 AnalysisRun 一致
    exp_dataset_id = (exp.dataset_id or "").strip()
    if exp_dataset_id and exp_dataset_id != dataset_id:
        return "", (
            f"实验的 dataset_id（{exp_dataset_id}）与分析记录的 "
            f"（{dataset_id}）不一致"
        )

    key, reason = resolve_owner_account_key_from_dataset(dataset_id)
    if not key:
        return "", reason or "无法从 Dataset 追溯账号身份"

    try:
        from app.services.own_account_store import load_dataset

        ds = load_dataset(dataset_id)
    except Exception:
        ds = None
    ds_role = (ds.account_role or "").strip() if ds else ""
    ds_uid = (ds.account_user_id or "").strip() if ds else ""

    # role 交叉校验
    for label, role in (
        ("实验", (exp.account_role or "").strip()),
        ("分析记录", (run.account_role or "").strip()),
    ):
        if role and ds_role and role != ds_role:
            return "", (
                f"{label}记录的 account_role={role!r} 与 Dataset 的 {ds_role!r} 不一致"
            )

    # uid 交叉校验（旧实验缺字段时跳过，但仍走原链路追溯）
    exp_uid = (exp.account_user_id or "").strip()
    if exp_uid and ds_uid and exp_uid.lower() != ds_uid.lower():
        return "", (
            f"实验记录的 account_user_id（{exp_uid}）与 Dataset 的 "
            f"（{ds_uid}）不一致"
        )

    return key, ""


def _snapshot_from_experiment(exp: CreationExperiment) -> MemorySource:
    """实验来源的最小快照（不复制完整对象）。"""
    execution = exp.execution
    conclusion = ""
    followups: List[str] = []
    observed: List[ObservedValue] = []
    if execution is not None:
        conclusion = (execution.conclusion or "") or ""
        followups = list(execution.followup_note_ids or [])
        observed = list(execution.observed_metrics or [])

    # 表现指标真实性标记：基线含模拟数据 → 标记
    data_is_synthetic = _observed_has_synthetic(observed) or any(
        bool(m.baseline_is_synthetic) for m in (exp.observation_metrics or [])
    )

    return MemorySource(
        source_kind="experiment",
        source_id=exp.experiment_id,
        captured_at=exp.created_at or exp.updated_at or "",
        title=exp.title or "",
        direction_ids=list(exp.direction_ids or []),
        direction_names=list(exp.direction_names or []),
        experiment_status=exp.status or "",
        experiment_conclusion=conclusion,
        evidence_work_ids=list(exp.evidence_work_ids or []),
        evidence_refs=list(exp.supporting_evidence or []),
        followup_note_ids=followups,
        metric_state=exp.metric_state or "",
        data_is_synthetic=data_is_synthetic,
    )


def build_candidate_from_experiment(
    exp: CreationExperiment,
    *,
    yaml_account_id: str = "",
) -> Tuple[Optional[CreatorMemoryEntry], str]:
    """从已完成评估的实验生成一条 candidate。

    返回 `(entry, reason)`；失败时 entry 为 None，reason 说明原因。
    """
    if exp is None:
        return None, "实验不存在"

    status = (exp.status or "").strip()
    if status != "evaluated":
        return None, f"实验状态为 {status!r}，只有 evaluated 才能生成候选"

    execution = exp.execution
    if execution is None:
        return None, "实验缺少执行记录"
    conclusion = (execution.conclusion or "").strip()
    if conclusion != EFFECTIVE_CONCLUSION:
        return None, (
            f"实验结论为 {conclusion!r}，只有 {EFFECTIVE_CONCLUSION!r} 可生成候选"
        )
    if not (execution.adopted_change or "").strip():
        return None, "实验缺少实际采用的内容调整（adopted_change）"
    if not (execution.followup_note_ids or []):
        return None, "实验缺少后续作品（followup_note_ids）"

    # --- 账号身份追溯（补充要求 A） ---
    key, reason = trace_experiment_owner_key(exp)
    if not key:
        return None, reason
    if (yaml_account_id or "").strip():
        from app.services.creator_memory_account import (
            resolve_owner_account_key_from_yaml,
            verify_same_owner,
        )

        yaml_key = resolve_owner_account_key_from_yaml(yaml_account_id)
        if not yaml_key:
            return None, (
                f"YAML 账号 {yaml_account_id} 未绑定 owner_account_key，不得写入"
            )
        if not verify_same_owner(key, yaml_key):
            return None, f"YAML 绑定与 Dataset 账号不一致：{yaml_key} != {key}"

    # --- 证据重核验 ---
    try:
        from app.services.module_b_evidence import verify_evidence_list
        from app.services.own_account_store import load_dataset

        ds = load_dataset((exp.dataset_id or "").strip())
    except Exception as e:
        return None, f"证据核验准备失败：{type(e).__name__}"
    if ds is None:
        return None, f"dataset 不存在：{exp.dataset_id}"

    # --- 数据质量门槛（账号身份 ≠ 内容真实可靠） ---
    # 先于证据核验：夹具语料的证据必然无法定位，
    # 若先跑证据核验会得到「证据未通过」这种掩盖真实原因的报错。
    try:
        from app.services.creator_memory_quality import check_dataset_quality

        ok, q_reason = check_dataset_quality(ds)
        if not ok:
            return None, f"数据质量不足：{q_reason}"
    except ImportError as e:
        return None, f"数据质量校验模块不可用：{e}"

    allowed = {w.note_id for w in (ds.works or [])}
    supports, rejects = verify_evidence_list(
        list(exp.supporting_evidence or []),
        works=ds.works or [],
        allowed_note_ids=allowed,
    )
    if not supports:
        return None, f"证据核验未通过（{len(rejects)} 条被拒），不得生成候选"
    if _evidence_has_synthetic(supports):
        return None, "证据链含模拟数据，不得进入长期记忆"

    try:
        from app.services.creator_memory_quality import check_evidence_quality

        ok, q_reason = check_evidence_quality(supports)
        if not ok:
            return None, f"数据质量不足：{q_reason}"
    except ImportError as e:
        return None, f"数据质量校验模块不可用：{e}"

    counters, _ = verify_evidence_list(
        list(exp.counter_evidence or []),
        works=ds.works or [],
        allowed_note_ids=allowed,
    )
    counters = [c for c in counters if not _is_synthetic_source(c.source or "")]

    observed = list(execution.observed_metrics or [])
    if _observed_has_synthetic(observed):
        return None, "观察值含模拟数据，不得进入长期记忆"

    # --- 构造候选 ---
    scope_level: MemoryScopeLevel = (
        "direction" if (exp.scope_level == "direction") else "account"
    )
    limitations = list(exp.limitations or [])
    if not limitations:
        limitations.append(
            "本次经验仅来自单次实验的人工评估，尚未获得独立复现，"
            "不得视为稳定规律。"
        )
    if exp.metric_state == "synthetic_simulation":
        limitations.append("表现向基线为模拟数据，不构成真实经营结论。")

    now = exp.updated_at or exp.created_at or ""
    entry = CreatorMemoryEntry(
        memory_id=new_memory_id(),
        owner_account_key=key,
        account_user_id=ds.account_user_id or "",
        # 角色跟随 Dataset（own / simulated），不再硬编码。
        # 前缀↔角色交叉校验由 creator_memory_store.save_entry 强制执行。
        account_role=(ds.account_role or "own"),
        conclusion=(exp.hypothesis or exp.title or "").strip(),
        scope_note=(
            f"适用于{('、'.join(exp.direction_names or []) or '整个账号')}"
            f"；证据覆盖 {exp.evidence_coverage} 篇作品。"
        ),
        scope_level=scope_level,
        direction_ids=list(exp.direction_ids or []),
        direction_names=list(exp.direction_names or []),
        sources=[_snapshot_from_experiment(exp)],
        evidence_refs=supports,
        counter_evidence=counters,
        observed_values=observed,
        followup_note_ids=list(execution.followup_note_ids or []),
        status="candidate",
        assertion_level="assessed",
        confidence=exp.confidence or "unknown",
        confidence_reason=exp.confidence_reason or "",
        limitations=limitations,
        created_at=now,
        updated_at=now,
    )
    return entry, ""


def save_candidate_from_experiment(
    exp: CreationExperiment,
    *,
    yaml_account_id: str = "",
) -> Tuple[Optional[CreatorMemoryEntry], str]:
    """生成并落盘一条候选。"""
    entry, reason = build_candidate_from_experiment(
        exp, yaml_account_id=yaml_account_id
    )
    if entry is None:
        return None, reason
    return save_entry(entry.owner_account_key, entry), ""


def _snapshot_from_experience_candidate(
    cand: ExperienceCandidate,
    *,
    analysis_id: str,
    note: str = "",
) -> MemorySource:
    """经验候选来源的最小快照（不复制完整对象）。"""
    return MemorySource(
        source_kind="experience_candidate",
        source_id=cand.candidate_id or "",
        captured_at="",
        title=(cand.conclusion or "")[:120],
        evidence_work_ids=[
            (r.note_id or "") for r in (cand.supporting_evidence or []) if r.note_id
        ],
        evidence_refs=list(cand.supporting_evidence or []),
        note=note or "",
    )


def _trace_candidate_owner_key(
    cand: ExperienceCandidate,
    *,
    analysis_id: str,
) -> Tuple[str, str]:
    """沿 AnalysisRun → Dataset 追溯 owner_account_key。

    与 `trace_experiment_owner_key` 同构，区别是来源没有 dataset_id 字段，
    只能通过 `analysis_id` 定位分析记录再取其 dataset_id。

    交叉校验：
    - 分析记录必须存在
    - 分析记录必须有 dataset_id
    - 候选必须属于该分析记录（candidate_id 在该分析的候选列表中）

    返回 `(owner_account_key, reason)`；失败时键为空串。
    """
    if cand is None:
        return "", "经验候选不存在"

    aid = (analysis_id or "").strip()
    if not aid:
        return "", "缺少 analysis_id，无法追溯账号身份"

    try:
        from app.services.module_b_analysis_store import load_analysis

        run = load_analysis(aid)
    except Exception as e:
        return "", f"分析记录载入失败：{type(e).__name__}"
    if run is None:
        return "", f"分析记录不存在：{aid}"

    # 候选必须属于该分析记录
    known = {c.candidate_id for c in (run.experience_candidates or [])}
    if cand.candidate_id and known and cand.candidate_id not in known:
        return "", (
            f"经验候选 {cand.candidate_id} 不属于分析记录 {aid}"
            "（候选与来源分析不匹配，拒绝写入）"
        )

    dataset_id = (run.dataset_id or "").strip()
    if not dataset_id:
        return "", f"分析记录缺少 dataset_id：{aid}"

    key, reason = resolve_owner_account_key_from_dataset(dataset_id)
    if not key:
        return "", reason or "无法从 Dataset 追溯账号身份"
    return key, ""


def _resolve_candidate_directions(
    *,
    cand: ExperienceCandidate,
    analysis: Any,
) -> Tuple[List[str], List[str], str]:
    """保守方向反查：候选证据作品 → 分析记录的内容方向。

    规则（保守，宁可落账号级也不伪造方向）：
    - 证据作品**明确全部落在同一个方向** → 方向级
    - 证据作品落在**多个方向** → 落账号级（跨方向观察不是多方向共同经验）
    - 证据作品**无法归属任何方向** → 落账号级
    - 归属冲突或信息不足 → 落账号级，**不伪造 direction_ids**

    返回 `(direction_ids, direction_names, 说明)`。
    """
    note_ids = {
        (r.note_id or "").strip()
        for r in (cand.supporting_evidence or [])
        if (r.note_id or "").strip()
    }
    if not note_ids:
        return [], "", "候选无证据作品，无法归属方向，落账号级"

    directions = []
    syn = getattr(analysis, "account_synthesis", None)
    if syn is not None:
        directions = list(getattr(syn, "content_directions", None) or [])

    if not directions:
        return [], [], "分析记录无内容方向，落账号级"

    hit_ids: List[str] = []
    hit_names: List[str] = []
    for d in directions:
        d_ids = {
            (nid or "").strip() for nid in (getattr(d, "note_ids", None) or []) if nid
        }
        if d_ids & note_ids:
            hit_ids.append(getattr(d, "direction_id", "") or "")
            hit_names.append(getattr(d, "name", "") or getattr(d, "direction_name", "") or "")

    hit_ids = [x for x in hit_ids if x]
    if not hit_ids:
        return [], "", "证据作品未匹配任何内容方向，落账号级"
    if len(hit_ids) > 1:
        return (
            [],
            "",
            f"证据作品跨越 {len(hit_ids)} 个内容方向"
            f"（{'、'.join(x for x in hit_names if x)}），"
            "属跨方向观察，落账号级，不生成方向关联",
        )
    return (
        hit_ids,
        [x for x in hit_names if x],
        f"证据作品唯一归属方向 {hit_names[0] if hit_names else hit_ids[0]}",
    )


# 候选结论中的拒绝信号：出现即视为「本次未能形成可靠观察」，
# 不得进入长期记忆（与 module_b_analysis_service._candidates_from_cross 同源判断）。
_REJECT_SIGNALS = ("证据不足以形成可靠", "无法形成可靠", "证据不足", "无法判断", "尚不能")


def build_candidate_from_experience_candidate(
    cand: ExperienceCandidate,
    *,
    analysis_id: str,
    yaml_account_id: str = "",
    now: str = "",
) -> Tuple[Optional[CreatorMemoryEntry], str]:
    """模块 B 经验候选 → CreatorMemory candidate。

    与 `build_candidate_from_experiment` 同构，复用其全部核验机制；
    差别在于来源追溯路径（analysis_id → AnalysisRun → Dataset）。

    语义边界：
    - 结果状态**固定** `candidate`，**绝不**直接产生 `confirmed`；
    - `assertion_level` **固定** `observation`
      （一次人工 promote 最多升 `assessed`，由 `apply_review` 保证）；
    - 不自动处置任何已有经验；并存关系只作提示（见 creator_memory_relations）。
    """
    if cand is None:
        return None, "经验候选不存在"

    conclusion = (cand.conclusion or "").strip()
    if not conclusion:
        return None, "经验候选结论为空"

    # 拒绝信号闸门：本次分析自己都说了「证据不足」，不得进长期记忆
    for sig in _REJECT_SIGNALS:
        if sig in conclusion:
            return None, (
                f"经验候选结论含拒绝信号「{sig}」，"
                "本次分析未能形成可靠观察，不得进入长期记忆"
            )

    # --- 账号身份追溯（analysis_id → AnalysisRun → Dataset） ---
    key, reason = _trace_candidate_owner_key(cand, analysis_id=analysis_id)
    if not key:
        return None, reason

    # --- YAML 账号一致性比对 ---
    if (yaml_account_id or "").strip():
        from app.services.creator_memory_account import (
            resolve_owner_account_key_from_yaml,
            verify_same_owner,
        )

        yaml_key = resolve_owner_account_key_from_yaml(yaml_account_id)
        if not yaml_key:
            return None, (
                f"YAML 账号 {yaml_account_id} 未绑定 owner_account_key，不得写入"
            )
        if not verify_same_owner(key, yaml_key):
            return None, f"YAML 绑定与 Dataset 账号不一致：{yaml_key} != {key}"

    # --- 数据质量门槛（账号身份 ≠ 内容真实可靠） ---
    try:
        from app.services.creator_memory_quality import check_dataset_quality
        from app.services.module_b_analysis_store import load_analysis
        from app.services.own_account_store import load_dataset

        analysis = load_analysis(analysis_id)
        ds = load_dataset((analysis.dataset_id or "").strip()) if analysis else None
    except Exception as e:
        return None, f"证据核验准备失败：{type(e).__name__}"
    if analysis is None:
        return None, f"分析记录不存在：{analysis_id}"
    if ds is None:
        return None, f"dataset 不存在：{analysis.dataset_id}"

    try:
        ok, q_reason = check_dataset_quality(ds)
        if not ok:
            return None, f"数据质量不足：{q_reason}"
    except ImportError as e:
        return None, f"数据质量校验模块不可用：{e}"

    # --- 证据重核验 ---
    try:
        from app.services.module_b_evidence import verify_evidence_list

        allowed = {w.note_id for w in (ds.works or [])}
        supports, rejects = verify_evidence_list(
            list(cand.supporting_evidence or []),
            works=ds.works or [],
            allowed_note_ids=allowed,
        )
    except Exception as e:
        return None, f"证据核验失败：{type(e).__name__}"
    if not supports:
        return None, f"证据核验未通过（{len(rejects)} 条被拒），不得生成候选"
    if _evidence_has_synthetic(supports):
        return None, "证据链含模拟数据，不得进入长期记忆"

    try:
        from app.services.creator_memory_quality import check_evidence_quality

        ok, q_reason = check_evidence_quality(supports)
        if not ok:
            return None, f"数据质量不足：{q_reason}"
    except ImportError as e:
        return None, f"数据质量校验模块不可用：{e}"

    counters, _ = verify_evidence_list(
        list(cand.counter_evidence or []),
        works=ds.works or [],
        allowed_note_ids=allowed,
    )
    counters = [c for c in counters if not _is_synthetic_source(c.source or "")]

    # --- 方向归属（保守反查） ---
    direction_ids, direction_names, dir_reason = _resolve_candidate_directions(
        cand=cand, analysis=analysis
    )
    scope_level: MemoryScopeLevel = "direction" if direction_ids else "account"

    # --- scope_note / limitations（promote 前置要求非空） ---
    scope_raw = (cand.scope or "").strip()
    scope_note = (
        f"适用于{'、'.join(direction_names) if direction_names else '整个账号'}"
        f"；{scope_raw}" if scope_raw else
        f"适用于{'、'.join(direction_names) if direction_names else '整个账号'}"
    )
    scope_note = scope_note.strip("； ")

    limitations: List[str] = []
    if (cand.data_limits or "").strip():
        limitations.append(f"样本与采集限制：{cand.data_limits.strip()}")
    if (cand.next_verification or "").strip():
        limitations.append(f"待验证：{cand.next_verification.strip()}")
    if (cand.confidence_reason or "").strip():
        limitations.append(f"置信判定依据：{cand.confidence_reason.strip()}")
    limitations.append(
        "本次经验来自单次作品分析的跨作品观察，尚未获得独立复现，"
        "不得视为稳定规律。"
    )
    limitations.append(dir_reason)

    # --- 并存关系提示（只提示，不处置） ---
    try:
        from app.services.creator_memory_relations import (
            detect_related_entries,
            format_related_hints,
        )
        from app.services.creator_memory_store import list_entries

        existing = list_entries(key)
    except Exception:
        existing = []

    entry = CreatorMemoryEntry(
        memory_id=new_memory_id(),
        owner_account_key=key,
        account_user_id=ds.account_user_id or "",
        account_role=(ds.account_role or "own"),
        conclusion=conclusion,
        scope_note=scope_note,
        scope_level=scope_level,
        direction_ids=list(direction_ids),
        direction_names=list(direction_names),
        sources=[
            _snapshot_from_experience_candidate(
                cand,
                analysis_id=analysis_id,
                note=dir_reason,
            )
        ],
        evidence_refs=supports,
        counter_evidence=counters,
        observed_values=[],
        followup_note_ids=[],
        status="candidate",
        assertion_level="observation",
        confidence=cand.confidence or "unknown",
        confidence_reason=cand.confidence_reason or "",
        limitations=limitations,
        created_at=now or "",
        updated_at=now or "",
    )

    # 提示写入来源快照的 note（不改已有经验）
    try:
        hints = detect_related_entries(entry, existing)
        hint_text = format_related_hints(hints)
        if hint_text and entry.sources:
            entry.sources[0].note = (
                f"{entry.sources[0].note}\n{hint_text}".strip()
            )
    except Exception:
        pass

    return entry, ""


def save_candidate_from_experience_candidate(
    cand: ExperienceCandidate,
    *,
    analysis_id: str,
    yaml_account_id: str = "",
    now: str = "",
) -> Tuple[Optional[CreatorMemoryEntry], str]:
    """生成并落盘一条来自经验候选的 candidate。"""
    entry, reason = build_candidate_from_experience_candidate(
        cand,
        analysis_id=analysis_id,
        yaml_account_id=yaml_account_id,
        now=now,
    )
    if entry is None:
        return None, reason
    return save_entry(entry.owner_account_key, entry), ""


def build_candidate_from_creator(
    *,
    owner_account_key: str,
    conclusion: str,
    scope_note: str,
    creator_rationale: str = "",
    direction_ids: Optional[List[str]] = None,
    direction_names: Optional[List[str]] = None,
    limitations: Optional[List[str]] = None,
    account_user_id: str = "",
    now: str = "",
) -> Tuple[Optional[CreatorMemoryEntry], str]:
    """创作者主动录入的经验 → candidate。

    `creator_confirmed` 的明确语义（避免伪装成已核验事实）：
    - **来源标记**：`is_creator_asserted=True` —— 创作者自述，
      未经评论核验、未经实验验证。
    - **证据要求**：必须提供 `creator_rationale`（创作者自己的判断依据）。
      没有 `EvidenceRef` 是**允许**的 —— 自述来源本来就不引用评论证据；
      但**必须**有 rationale，否则无法审核，直接拒绝。
    - **assertion_level**：固定为 `observation`。
      即便被人工 promote 到 `confirmed`，
      也**不会**自动变成 `assessed` —— 自述不等于评估结论。
    - **Writer 使用边界**：`creator_confirmed` 来源**单独**不能作为
      `established` 的独立复现来源（见 creator_memory_review）。
    """
    from app.services.creator_memory_store import (
        is_simulated_owner_key,
        is_valid_owner_account_key,
    )

    key = (owner_account_key or "").strip()
    if not is_valid_owner_account_key(key):
        return None, "非法或缺失 owner_account_key，不得写入"
    # 角色跟随键前缀：sim_* → simulated；own_* → own。
    role = "simulated" if is_simulated_owner_key(key) else "own"
    text = (conclusion or "").strip()
    if not text:
        return None, "经验结论不能为空"
    scope = (scope_note or "").strip()
    if not scope:
        return None, "适用范围说明不能为空"
    rationale = (creator_rationale or "").strip()
    if not rationale:
        return None, (
            "创作者自述来源必须记录判断依据（creator_rationale），否则无法审核"
        )

    lims = list(limitations or [])
    if not lims:
        lims.append(
            "创作者自述经验，未经评论核验与实验验证，不得视为已验证结论。"
        )

    entry = CreatorMemoryEntry(
        memory_id=new_memory_id(),
        owner_account_key=key,
        account_user_id=account_user_id or "",
        account_role=role,
        conclusion=text,
        scope_note=scope,
        scope_level="direction" if direction_ids else "account",
        direction_ids=list(direction_ids or []),
        direction_names=list(direction_names or []),
        sources=[
            MemorySource(
                source_kind="creator_confirmed",
                source_id="",
                captured_at=now or "",
                title=text,
                direction_ids=list(direction_ids or []),
                direction_names=list(direction_names or []),
                note="创作者主动确认（自述来源，未经核验）",
            )
        ],
        status="candidate",
        assertion_level="observation",
        confidence="unknown",
        confidence_reason="创作者主动录入，未经证据核验",
        limitations=lims,
        creator_rationale=rationale,
        is_creator_asserted=True,
        created_at=now or "",
        updated_at=now or "",
    )
    return entry, ""


__all__ = [
    "CandidateError",
    "EFFECTIVE_CONCLUSION",
    "trace_experiment_owner_key",
    "build_candidate_from_experiment",
    "save_candidate_from_experiment",
    "build_candidate_from_experience_candidate",
    "save_candidate_from_experience_candidate",
    "build_candidate_from_creator",
]
