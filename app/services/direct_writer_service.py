"""
Direct 阶段 B：在 angle_confirmed 后复用 run_agent_pipeline 写稿。

材料仅来自当前 DirectTask.run_id；机会仅来自 angle_snapshot.opportunity。
不读 ResearchSession / handoff / xhs_crawl_result；不调用 Critic。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.models.external_facts import ExternalFactBlock
from app.models.schemas import (
    AgentGeneratedTopicWithContents,
    AgentRunRequest,
    AgentRunResponse,
    ContentGenerateRequest,
    NoteItem,
    OpportunityCandidate,
    OpportunityEvidenceItem,
    TopicItem,
)
from app.services.analysis_service import analyze_notes
from app.services.content_service import (
    DEFAULT_CONTENT_PROMPT_PATH,
    generate_contents,
    render_prompt,
)
from app.services.direct_expression_strategy import (
    build_strategy_input_snapshot,
    decide_expression_strategy,
    decision_to_trace_dict,
    format_strategy_constraint_block,
)
from app.services.direct_insights_service import (
    DirectTaskInsightsError,
    items_to_note_items,
    load_task_bound_items,
)
from app.services.direct_task_store import _utc_now, load_task, save_task
from app.services.evidence_scope import build_evidence_scope, format_evidence_scope
from app.services.experience_confirmation import (
    DIRECT_AUTHENTICITY_BLOCK,
    apply_sentence_change_to_writer_result,
    build_experience_confirmation,
    format_creator_experience_block,
)
from app.services.writing_ammo import WritingAmmoPack, build_writing_ammo
from app.services.material_blocks import merge_material_blocks
from app.services.writing_intent import (
    compose_ammo_goal,
    confirmed_direction_text,
    format_task_context,
    merge_writing_context_blocks,
)

# Direct 写稿默认 tone：不预设「真实分享」，避免污染表达策略
DIRECT_DEFAULT_TONE = ""
DIRECT_TONE_PLACEHOLDER = "由表达策略与任务决定"

# Direct 专属：已确认选题的标题约束。
# 仅注入 Direct 路径（aligned_intent_context），不进入共享正文 Prompt ——
# 共享路径的选题由 LLM 生成，不存在「用户确认过的标题」这回事。
DIRECT_CONFIRMED_TOPIC_BLOCK = (
    "【已确认选题（标题不可改写）】\n"
    "上面的「选题标题」是用户已确认的完整选题方案，与证据、切入角度、注意事项绑定。\n"
    "标题必须**逐字使用**该标题，不要润色、不要换措辞、不要另起标题；"
    "你只负责写正文与 tags。\n"
    "正文可以比标题更细，但不得偏离这个选题方向，也不得超出「已确认机会」块里的证据与局限。"
)


class DirectWriterError(Exception):
    def __init__(self, code: str, message: str, *, task: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.task = task


def _public_from_rec(rec: Dict[str, Any]) -> Dict[str, Any]:
    from app.services.direct_task_service import _public_task

    return _public_task(rec)


def _opportunity_candidate_from_snapshot(angle_snapshot: Dict[str, Any]) -> OpportunityCandidate:
    opp = angle_snapshot.get("opportunity")
    if not isinstance(opp, dict) or not str(opp.get("title") or "").strip():
        # 回退：用 angle 字段拼装
        title = str(angle_snapshot.get("title") or "").strip()
        if not title:
            raise DirectWriterError("missing_opportunity", "确认快照缺少可写的 opportunity.title")
        evidence = []
        for e in angle_snapshot.get("evidence") or []:
            if not isinstance(e, dict):
                continue
            text = str(e.get("quote") or e.get("text") or "").strip()
            if not text:
                continue
            evidence.append(
                OpportunityEvidenceItem(
                    note_id=str(e.get("note_id") or ""),
                    note_title=str(e.get("note_title") or ""),
                    kind=str(e.get("kind") or "body"),
                    text=text[:160],
                )
            )
        return OpportunityCandidate(
            index=0,
            title=title,
            audience_need=str(angle_snapshot.get("angle") or ""),
            novelty=str(angle_snapshot.get("why") or ""),
            limitations=str(angle_snapshot.get("caution") or ""),
            claim_type="interpretation",
            evidence_strength="medium",
            evidence=evidence,
        )
    ev_items = []
    for e in opp.get("evidence") or []:
        if not isinstance(e, dict):
            continue
        text = str(e.get("text") or "").strip()
        if not text:
            continue
        ev_items.append(
            OpportunityEvidenceItem(
                note_id=str(e.get("note_id") or ""),
                note_title=str(e.get("note_title") or ""),
                kind=str(e.get("kind") or "body"),
                text=text[:160],
            )
        )
    return OpportunityCandidate(
        index=int(opp.get("index") or 0),
        title=str(opp.get("title") or "").strip(),
        audience_need=str(opp.get("audience_need") or ""),
        novelty=str(opp.get("novelty") or ""),
        limitations=str(opp.get("limitations") or ""),
        claim_type=str(opp.get("claim_type") or "interpretation"),
        evidence_strength=str(opp.get("evidence_strength") or "medium"),
        evidence=ev_items,
    )


def _confirmed_snapshot_fields(
    angle_snapshot: Dict[str, Any],
) -> Dict[str, Any]:
    """从用户确认快照中取回完整选题方案的各字段（唯一权威来源）。

    产品语义：用户点选候选并确认后，确认的是**一份完整的选题方案**
    （title / angle / why / caution / evidence / claim_type / evidence_strength），
    写稿阶段必须原样继承，不得由任何二次生成替换或覆盖。

    兼容两种入参形状：
    - `angle_snapshot` 形状：顶层有 title/angle/why/caution，并可能带 `opportunity` 子字典。
    - `OpportunityCandidate` 形状：只有 title/audience_need/novelty/limitations 等扁平字段。
    两者语义等价，取值时互为回退。
    """
    snap = angle_snapshot or {}
    opp = snap.get("opportunity") if isinstance(snap.get("opportunity"), dict) else {}

    def _pick(*keys: str) -> str:
        for k in keys:
            v = str(snap.get(k) or "").strip()
            if v:
                return v
        for k in keys:
            v = str(opp.get(k) or "").strip()
            if v:
                return v
        return ""

    evidence: List[Dict[str, Any]] = []
    raw_ev = snap.get("evidence")
    if not isinstance(raw_ev, list) or not raw_ev:
        raw_ev = opp.get("evidence") if isinstance(opp.get("evidence"), list) else []
    for e in raw_ev or []:
        if not isinstance(e, dict):
            continue
        text = str(e.get("text") or e.get("quote") or "").strip()
        if not text:
            continue
        evidence.append(
            {
                "note_id": str(e.get("note_id") or ""),
                "note_title": str(e.get("note_title") or ""),
                "kind": str(e.get("kind") or "body"),
                "text": text,
            }
        )

    return {
        "title": _pick("title"),
        "angle": _pick("angle", "audience_need"),
        "why": _pick("why", "novelty"),
        "caution": _pick("caution", "limitations"),
        "evidence": evidence,
        "claim_type": str(opp.get("claim_type") or snap.get("claim_type") or "interpretation"),
        "evidence_strength": str(
            opp.get("evidence_strength") or snap.get("evidence_strength") or "medium"
        ),
    }


def _confirmed_topic_from_snapshot(angle_snapshot: Dict[str, Any]) -> TopicItem:
    """由用户确认的选题快照构造 Writer 实际使用的选题。

    Direct 写稿阶段的选题**唯一来源**是用户确认的快照 ——
    不再由 LLM 重新生成，避免替换标题、丢失 angle、破坏证据绑定。

    reason 取快照的 `why`（选择原因）；`angle`（切入角度）不混进 reason，
    它通过 content_angle 与【用户选中的内容机会】块分别传递。
    """
    fields = _confirmed_snapshot_fields(angle_snapshot)
    title = fields["title"]
    if not title:
        raise DirectWriterError(
            "missing_opportunity",
            "确认快照缺少可写的选题标题（angle_snapshot.title），不能写稿。",
        )
    return TopicItem(title=title, reason=fields["why"])


def _normalize_direct_tone(tone: Optional[str]) -> str:
    """保留调用方显式传入的 tone；仅把缺省空值保持为空（不再默认真实分享）。"""
    return (tone or "").strip()


def build_agent_request_for_direct_task(
    rec: Dict[str, Any],
    *,
    notes: list[NoteItem],
    audience: str = "大学生女性",
    tone: str = DIRECT_DEFAULT_TONE,
    topic_count: int = 1,
    content_count_per_topic: int = 1,
) -> AgentRunRequest:
    """组装 Writer 请求（纯函数，便于测试与案例记录）。"""
    snap = rec.get("angle_snapshot")
    if not isinstance(snap, dict):
        raise DirectWriterError("not_confirmed", "尚未确认创作选题，不能写稿")
    opp_cand = _opportunity_candidate_from_snapshot(snap)

    brief = rec.get("research_brief") if isinstance(rec.get("research_brief"), dict) else {}
    subject = (rec.get("subject") or brief.get("subject") or "").strip()
    task_goal = (rec.get("user_goal") or brief.get("task_goal") or "").strip()
    # Direct 兼容：若任务/Brief 已带新字段则透传；缺省不额外 LLM 拆分
    creation_goal = str(
        rec.get("creation_goal") or brief.get("creation_goal") or ""
    ).strip()
    research_request = str(
        rec.get("research_request") or brief.get("research_request") or ""
    ).strip()
    # 内容角度：**用户确认的 angle 优先**。
    # rec["content_angle"] 是任务创建时写入的原始角度，可能与用户后来点选的
    # 候选角度不一致（实测两者确实不同）。确认快照代表用户最终选择，优先。
    confirmed_angle = (snap.get("angle") or "").strip()
    task_angle = (rec.get("content_angle") or brief.get("content_angle") or "").strip()
    angle = confirmed_angle or task_angle
    # P2-A：creation_goal 只保留 Brief/任务上的用户明确交付承诺；空则保持为空。
    # 不得用确认标题/角度填充。推断执行目标在 pipeline 内用 infer_execution_goal 计算。

    constraints = (rec.get("writing_constraints") or "").strip()
    creator_exp = (rec.get("creator_experience") or "").strip()
    writer_block = (snap.get("writer_opportunity_block") or "").strip()
    aligned_parts = []
    if constraints:
        aligned_parts.append(f"【写稿要求】\n{constraints}")
    exp_block = format_creator_experience_block(creator_exp)
    if exp_block:
        aligned_parts.append(exp_block)
    # Authenticity：Direct/B.1 经历边界短块，仍走 aligned 注入（与全局 Prompt 的经历边界互补，不重复 Expression）。
    # Expression Norms：已并入全局唯一正文 Prompt（content_generation_prompt.txt），避免双份追加。
    aligned_parts.append(DIRECT_AUTHENTICITY_BLOCK)
    aligned_parts.append(DIRECT_CONFIRMED_TOPIC_BLOCK)
    if writer_block:
        # 额外保留确认时生成的块，便于案例核对；pipeline 仍会用 snapshot 再 format 一次
        aligned_parts.append("【已确认机会（Direct 存档块）】\n" + writer_block[:1200])
    aligned = "\n\n".join(aligned_parts)

    return AgentRunRequest(
        audience=audience or "大学生女性",
        tone=_normalize_direct_tone(tone),
        topic_count=max(1, min(int(topic_count), 3)),
        content_count_per_topic=max(1, min(int(content_count_per_topic), 3)),
        items=notes,
        material_source="items",
        research_subject=subject,
        task_goal=task_goal,
        creation_goal=creation_goal,
        research_request=research_request,
        content_angle=angle,
        writing_constraints=constraints,
        account_id=(rec.get("account_id") or None),
        enable_content_opportunities=False,
        selected_opportunity_snapshot=opp_cand,
        aligned_intent_context=aligned,
        # CreatorMemory（Stage 4 / P2）：从任务存档读取开关，**不再硬编码 False**。
        # 默认 False（存量任务无该字段 → 按关闭处理）→ Writer 完全不注入经验。
        use_creator_memory=bool(rec.get("use_creator_memory")),
        # 内容方向 id：方向级经验需与当前方向相交才注入（既有闸门③，不改）。
        current_direction_ids=list(rec.get("current_direction_ids") or []),
        # CreatorReference：用户明确选择的外部参考档案（profile_id + 版本）。
        # 空 → Writer 完全不读取、不注入任何参考创作指导。
        creator_reference_profile_id=(
            str(rec.get("creator_reference_profile_id") or "").strip() or None
        ),
        creator_reference_version=rec.get("creator_reference_version"),
        prompt_template_path=None,
    )


def _opportunity_summary_text(agent_req: AgentRunRequest) -> str:
    snap = agent_req.selected_opportunity_snapshot
    if snap is None:
        return ""
    if hasattr(snap, "model_dump"):
        data = snap.model_dump(mode="json")
    else:
        data = dict(snap or {})
    parts = [
        str(data.get("title") or "").strip(),
        str(data.get("audience_need") or "").strip(),
        str(data.get("novelty") or "").strip(),
        str(data.get("limitations") or "").strip(),
    ]
    return " | ".join(p for p in parts if p)


def _opportunity_limitations_text(agent_req: AgentRunRequest) -> str:
    """已确认机会块的「证据局限」文本（供证据范围块如实引用）。"""
    snap = agent_req.selected_opportunity_snapshot
    if snap is None:
        return ""
    if hasattr(snap, "model_dump"):
        data = snap.model_dump(mode="json")
    else:
        data = dict(snap or {})
    return str(data.get("limitations") or "").strip()


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _estimate_tokens(text: str) -> int:
    """粗估 token 数（中文按 ~1.5 字/token，ASCII 按 ~4 字符/token）。

    仅用于落盘测量与容量预警，不用于精确计费。
    目标模型为 deepseek-chat（64K 上下文）；若模型变更需重新评估。
    """
    s = text or ""
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    other = len(s) - cjk
    return int(cjk / 1.5 + other / 4) + 1


_BLOCK_HEADER_RE = re.compile(r"^【[^】]{1,40}】", re.MULTILINE)


def _context_block_headers(text: str) -> List[str]:
    """列出 task_context 的块标题（用于摘要，不重复保存整段上下文）。"""
    out: List[str] = []
    for m in _BLOCK_HEADER_RE.finditer(text or ""):
        h = m.group(0)
        if h not in out:
            out.append(h)
    return out


def _sha256_file(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def _write_text_artifact(run_id: str, name: str, text: str) -> str:
    """把文本证据写入 writer run 目录（仅调试产物，不进 Task / 前端）。"""
    from app.services.debug_artifacts import run_dir

    path = run_dir(run_id) / name
    path.write_text(text or "", encoding="utf-8")
    return str(path)


def _append_writer_run_summary(rec: Dict[str, Any], strategy_trace: Dict[str, Any]) -> None:
    """把本次 writer_run 摘要追加到 Task 的 writer_runs[]（阶段 A 追溯性）。

    只存摘要与产物路径，不复制策略正文 / Prompt 正文，避免 Task 记录膨胀与敏感内容扩散。
    """
    traces = strategy_trace.get("content_request_traces") or []
    first = traces[0] if traces else {}
    writer_run_id = str(strategy_trace.get("writer_run_id") or "")
    strategy = strategy_trace.get("strategy") or {}
    artifacts = {
        "strategy": f"data/debug/runs/{writer_run_id}/02b_expression_strategy.json",
        "writer_prompt": f"data/debug/runs/{writer_run_id}/04_writer_prompt.txt",
        "writer_prompt_meta": f"data/debug/runs/{writer_run_id}/04_writer_prompt.json",
        "result": f"data/debug/runs/{writer_run_id}/03_agent_generated.json",
    }
    summary = {
        "writer_run_id": writer_run_id,
        "research_run_id": str(strategy_trace.get("research_run_id") or ""),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "strategy_status": str(strategy_trace.get("status") or ""),
        "strategy_genre": str(strategy.get("genre") or ""),
        "strategy_stance": str(strategy.get("stance") or ""),
        "strategy_first_person_policy": str(strategy.get("first_person_policy") or ""),
        "strategy_block_sha256": str(strategy_trace.get("strategy_block_sha256") or ""),
        "writer_prompt_sha256": str(first.get("writer_prompt_sha256") or ""),
        "prompt_template_sha256": str(first.get("prompt_template_sha256") or ""),
        "content_type": str(first.get("content_type") or ""),
        "artifacts": artifacts,
    }
    runs = rec.get("writer_runs")
    if not isinstance(runs, list):
        runs = []
    runs.append(summary)
    rec["writer_runs"] = runs


def _build_external_research_kwargs(
    *,
    existing_fact_block: Optional[ExternalFactBlock] = None,
    extra_kwargs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """组装传给 build_writing_ammo 的 external_research_kwargs。

    职责单一：把「已有外部材料」+「调用方附加参数」拼成一份 kwargs，
    交给 writing_ammo 处理（SKIP 复用 / 失败兜底 / 合并）。
    调用方参数优先，但**不允许**覆盖已有材料本身。
    """
    out: Dict[str, Any] = dict(extra_kwargs or {})
    if existing_fact_block is not None:
        out["existing_fact_block"] = existing_fact_block
    return out


def run_direct_content_pipeline(
    agent_req: AgentRunRequest,
    *,
    creator_experience: str = "",
    allow_fictional_experience: bool = True,
    task_id: str = "",
    research_run_id: str = "",
    enable_external_research: bool = True,
    existing_fact_block: Optional[ExternalFactBlock] = None,
    external_research_kwargs: Optional[Dict[str, Any]] = None,
) -> Tuple[AgentRunResponse, Dict[str, Any]]:
    """
    Direct 专用成文编排（不改共享 run_agent_pipeline）：
    analyze → writing_ammo → [用户确认的选题方案] → 表达策略决策 → generate_contents

    选题唯一来源：`selected_opportunity_snapshot`（用户确认的完整选题方案）。
    此处**不再**调用 generate_topics —— 二次生成会替换标题、丢弃 angle，
    并破坏 title↔evidence 的绑定关系。

    enable_external_research：请求级外研开关，默认 True（与历史生产一致）。
    False 时不触发 Assessment / ReAct / 外部材料装配。

    阶段 A 追溯性：产出 writer_run 快照（策略快照 + Writer 实际 Prompt + SHA），
    并与 task_id / research_run_id 双向绑定。
    """
    from app.services.content_opportunity import format_selected_opportunity_block
    from app.services.debug_artifacts import new_run_id, save_stage
    from app.services.debug_direct_research_sidecar import (
        SIDECAR_KWARG,
        DirectResearchSidecar,
    )

    run_id = new_run_id("direct_writer")
    # P1-1B：旁路观测 Sidecar（不注入模型输入；失败不阻断写稿）
    p1_sidecar = DirectResearchSidecar(
        writer_run_id=run_id,
        task_id=task_id,
        research_run_id=research_run_id,
    )
    strategy_trace: Dict[str, Any] = {}
    from app.services.delivery_coverage_diag import DIAG_STATUS_UNAVAILABLE

    delivery_diag_status = DIAG_STATUS_UNAVAILABLE
    try:
        subject = (agent_req.research_subject or "").strip()
        task_goal = (agent_req.task_goal or "").strip()
        creation_goal = str(getattr(agent_req, "creation_goal", "") or "").strip()
        research_request = str(getattr(agent_req, "research_request", "") or "").strip()
        writing_constraints = str(
            getattr(agent_req, "writing_constraints", "") or ""
        ).strip()
        notes = list(agent_req.items or [])

        # ── 先取用户确认的选题方案，再据此确定角度 ──────────────────
        # 顺序很重要：确认快照的 angle 必须**优先于**任务创建时写入的 content_angle。
        snap = agent_req.selected_opportunity_snapshot
        snap_data: Dict[str, Any] = {}
        if snap is not None:
            snap_data = snap.model_dump(mode="json") if hasattr(snap, "model_dump") else dict(snap)
        confirmed_fields = _confirmed_snapshot_fields(snap_data)
        confirmed_topic = _confirmed_topic_from_snapshot(snap_data)

        angle = confirmed_fields["angle"] or (agent_req.content_angle or "").strip()
        # P2-A：仅在无用户明确承诺时推断执行目标；有承诺则不另造推断冒充。
        from app.services.writing_intent import infer_execution_goal

        inferred_execution_goal = ""
        if not creation_goal:
            inferred_execution_goal = infer_execution_goal(
                confirmed_title=str(
                    confirmed_fields.get("title") or snap_data.get("title") or ""
                ).strip(),
                confirmed_angle=angle,
                content_angle=angle,
                subject=subject,
            )

        intent_block = format_task_context(
            research_subject=subject,
            task_goal=task_goal,
            content_angle=angle,
            creation_goal=creation_goal,
            research_request=research_request,
            writing_constraints=writing_constraints,
            inferred_execution_goal=inferred_execution_goal,
        )
        aligned_intent = (agent_req.aligned_intent_context or "").strip()
        if aligned_intent:
            intent_block = merge_writing_context_blocks(aligned_intent, intent_block)

        opportunity_block = ""
        if snap is not None:
            opportunity_block = format_selected_opportunity_block(snap_data) or ""

        # CreatorMemory（Stage 4 / P2）：Direct 写稿此前**读取了开关但没有合并经验块**，
        # 导致 use_creator_memory=true 时正文提示词里从无经验。
        # 这里复用既有 build_memory_context（账号隔离 / 注入门槛 / 检索规则全部沿用，
        # 不另立一套）；开关关闭时它直接返回空串。
        memory_block = ""
        try:
            from app.services.creator_memory_injection import build_memory_context

            memory_block = build_memory_context(
                (agent_req.account_id or ""),
                use_creator_memory=bool(agent_req.use_creator_memory),
                selected_memory_ids=getattr(agent_req, "selected_memory_ids", None),
                research_subject=subject,
                content_angle=angle,
                task_goal=task_goal,
                direction_ids=list(agent_req.current_direction_ids or []) or None,
            )
        except Exception:
            memory_block = ""

        # CreatorReference 外部参考创作者的**创作指导**（用户明确选择时）。
        # 默认未指定 profile_id → 完全不读取、不注入。
        # ⚠️ 与 memory_block 语义不同：本块是**外部**创作者的方法论，不是本人账号经验；
        #    只影响写法与组织，不作为事实来源。
        reference_block = ""
        reference_info: Dict[str, Any] = {
            "profile_id": "",
            "version": None,
            "injected": False,
        }
        try:
            from app.services.creator_reference_injection import (
                build_reference_context,
                reference_trace,
            )

            ref_pid = getattr(agent_req, "creator_reference_profile_id", None)
            ref_ver = getattr(agent_req, "creator_reference_version", None)
            reference_block = build_reference_context(ref_pid, version=ref_ver)
            reference_info = reference_trace(ref_pid, version=ref_ver)
        except Exception:
            reference_block = ""
            reference_info = {"profile_id": "", "version": None, "injected": False}

        base_task_context = merge_writing_context_blocks(
            intent_block, opportunity_block, memory_block, reference_block
        )
        ammo_goal = compose_ammo_goal(
            research_subject=subject,
            task_goal=task_goal,
            content_angle=angle,
            creation_goal=creation_goal,
            # ⚠️ **2026-12-02（B2 / C4）**：把**已确认的选题方案**接进素材排序信号。
            # ⚠️ 来源 = 既有 `_confirmed_snapshot_fields`（同一套判定，不另立一套）。
            confirmed_title=str(
                confirmed_fields.get("title") or snap_data.get("title") or ""
            ).strip(),
            confirmed_angle=str(confirmed_fields.get("angle") or angle or "").strip(),
        )

        analysis_result = analyze_notes(notes)
        save_stage("01_analysis", analysis_result, run_id=run_id)

        _ext_kw = _build_external_research_kwargs(
            existing_fact_block=existing_fact_block,
            extra_kwargs=external_research_kwargs,
        )
        if enable_external_research:
            _ext_kw[SIDECAR_KWARG] = p1_sidecar
        try:
            ammo_pack = build_writing_ammo(
                notes,
                audience=agent_req.audience or "",
                goal=ammo_goal,
                topic=subject,
                angle=angle,
                # ⚠️ **2026-12-02**：把用户**已确认的方向**也接进外部源判定输入。
                # ⚠️ 来源 = 既有 `_confirmed_snapshot_fields`（同一套判定，不另立一套）。
                confirmed_direction=confirmed_direction_text(
                    str(
                        confirmed_fields.get("title") or snap_data.get("title") or ""
                    ).strip(),
                    str(confirmed_fields.get("angle") or angle or "").strip(),
                ),
                task_goal=task_goal,
                creation_goal=creation_goal,
                research_request=research_request,
                enable_external_research=bool(enable_external_research),
                # ── 材料复用接线（P0-3）───────────────────────────────
                # 把「已有外部材料」与「外研调用参数」真正传下去：
                # 否则上一轮已经核验过的材料在这一轮会被静默丢掉。
                external_research_kwargs=_ext_kw,
            )
        except Exception as e:
            ammo_pack = WritingAmmoPack(degraded=[f"ammo_build_fail:{type(e).__name__}"])
            try:
                p1_sidecar.note_error("build_writing_ammo", e)
            except Exception:
                pass
        if not enable_external_research:
            try:
                p1_sidecar.record_external_research(
                    branch="external_research_disabled",
                    called_run_external_research=False,
                )
                p1_sidecar.record_ammo_render(
                    external_reference_block=getattr(
                        ammo_pack, "external_reference_block", ""
                    )
                    or "",
                    degraded=list(getattr(ammo_pack, "degraded", None) or []),
                )
            except Exception as e:
                try:
                    p1_sidecar.note_error("record_disabled_branch", e)
                except Exception:
                    pass
        save_stage("01b_writing_ammo", ammo_pack.to_dict(), run_id=run_id)

        # ── M3-B 诊断层：材料覆盖诊断（纯规则 · 不改 Writer/Strategy）──
        # DIAGNOSTIC_ONLY：不注入 task_context；不自动 continue；不触发外搜。
        # 诊断执行与 debug 落盘分离：save_stage 失败不得把成功态改成 unavailable。
        from app.services.delivery_coverage_diag import (
            diagnose_delivery_coverage,
            map_delivery_diag_status,
        )

        coverage_payload: Optional[Dict[str, Any]] = None
        try:
            coverage_diag = diagnose_delivery_coverage(
                creation_goal=creation_goal,
                inferred_execution_goal=inferred_execution_goal,
                content_angle=angle,
                ammo_pack=ammo_pack,
            )
            delivery_diag_status = map_delivery_diag_status(coverage_diag)
            coverage_payload = coverage_diag.to_dict()
        except Exception as e:
            delivery_diag_status = map_delivery_diag_status(None, failed=True)
            coverage_payload = {
                "error": f"{type(e).__name__}:{e}",
                "flags": {
                    "diagnostic_failed": True,
                    "writer_unchanged": True,
                },
                "exit_advice": None,
                "delivery_diag_status": delivery_diag_status,
            }
        try:
            save_stage(
                "02a_delivery_coverage_diag",
                coverage_payload
                if coverage_payload is not None
                else {
                    "flags": {"diagnostic_failed": True, "writer_unchanged": True},
                    "delivery_diag_status": delivery_diag_status,
                },
                run_id=run_id,
            )
        except Exception:
            pass
        # delivery_diag_status 保留在局部变量；strategy_trace 在决策后写入（见下）。

        # Writer 材料：内容 + 受众 + 外部事实（不含写法参考，防双头指挥）。
        # 第一版 Writer 与 Critic 共用同一份外部事实块（critic_and_revise 只有
        # 单一材料入口 audience_insights，且 Direct 逐字复用 writer_result.audience_insights）。
        # _as_block_text 会忽略测试替身等非字符串值，避免污染材料包。
        from app.services.material_blocks import _as_block_text

        insights_text = merge_material_blocks(
            ammo_pack.content_material_block,
            ammo_pack.audience_insight_block,
            _as_block_text(getattr(ammo_pack, "external_reference_block", "")),
        )
        # Strategy 材料：内容 → 外部事实 → 写法参考 → 受众（主轴收编用）。
        from app.services.material_blocks import merge_strategy_insight_blocks

        strategy_insights_text = merge_strategy_insight_blocks(
            ammo_pack.content_material_block,
            ammo_pack.audience_insight_block,
            ammo_pack.style_reference_block,
            _as_block_text(getattr(ammo_pack, "external_reference_block", "")),
        )

        # ── 选题唯一来源：用户确认的快照 ─────────────────────────────
        # Direct 写稿阶段的选题**唯一来源**是用户在候选阶段确认的那一份快照。
        # 注：候选选题生成阶段（angle_candidates）不受影响，仍在别处生成。
        topic_title = confirmed_topic.title
        topic_reason = confirmed_topic.reason

        # 02_topics.json：文件名保留（兼容既有消费者），语义改为「用户确认的选题方案」。
        save_stage(
            "02_topics",
            {
                "source": "user_confirmed",
                "generated_by_llm": False,
                "note": (
                    "Direct 写稿阶段不再执行 LLM 选题生成；本文件记录用户确认的完整选题方案。"
                    "候选选题生成阶段（angle_candidates）不受影响。"
                ),
                "topics": [confirmed_topic.model_dump()],
                "confirmed_snapshot": confirmed_fields,
            },
            run_id=run_id,
        )

        opp_summary = _opportunity_summary_text(agent_req)
        # 证据范围：只描述覆盖面，不判定充分性；不可判定项显式标记为未知。
        evidence_scope_text = format_evidence_scope(
            build_evidence_scope(
                ammo_pack,
                goal=ammo_goal,
                topic=subject,
                angle=angle,
                opportunity_limitations=_opportunity_limitations_text(agent_req),
                external_fact_block=(
                    getattr(ammo_pack, "external_reference_block", "") or ""
                ),
            )
        )
        from app.services.creator_experience_utils import (
            coerce_allow_fictional_experience,
            is_provided_creator_experience,
        )

        allow_f = coerce_allow_fictional_experience(
            allow_fictional_experience, default=True
        )
        has_exp = is_provided_creator_experience(creator_experience)
        # P2-A：创作目标 / 推断执行目标 / 确认角度三者分轨；禁止 creation_goal or angle。
        input_snap = build_strategy_input_snapshot(
            topic=topic_title,
            reason=topic_reason,
            task_goal=task_goal,
            content_angle=angle,
            tone=agent_req.tone or DIRECT_TONE_PLACEHOLDER,
            audience=agent_req.audience or "",
            research_subject=subject,
            creator_experience=creator_experience,
            audience_insights=strategy_insights_text,
            opportunity_summary=opp_summary,
            evidence_scope=evidence_scope_text,
            allow_fictional_experience=allow_f,
            creation_goal=creation_goal,
            inferred_execution_goal=inferred_execution_goal,
        )
        decision = decide_expression_strategy(
            topic=topic_title,
            reason=topic_reason,
            task_goal=task_goal,
            content_angle=angle,
            tone=agent_req.tone or DIRECT_TONE_PLACEHOLDER,
            audience=agent_req.audience or "",
            research_subject=subject,
            creator_experience=creator_experience,
            audience_insights=strategy_insights_text,
            opportunity_summary=opp_summary,
            evidence_scope=evidence_scope_text,
            allow_fictional_experience=allow_f,
            creation_goal=creation_goal,
            inferred_execution_goal=inferred_execution_goal,
        )
        strategy_trace = decision_to_trace_dict(decision, input_snapshot=input_snap)
        strategy_block = format_strategy_constraint_block(
            decision.strategy,
            has_creator_experience=has_exp,
            allow_fictional_experience=allow_f,
        )
        task_context = merge_writing_context_blocks(base_task_context, strategy_block)
        strategy_block_sha = _sha256_text(strategy_block)
        strategy_trace["task_id"] = task_id
        strategy_trace["research_run_id"] = research_run_id
        strategy_trace["writer_run_id"] = run_id
        # 供 sync 层写入任务一等字段后 pop；不得留在 writer_input_trace（产品锁定）。
        strategy_trace["delivery_diag_status"] = delivery_diag_status
        strategy_trace["strategy_block_sha256"] = strategy_block_sha
        strategy_trace["final_task_context_sha256"] = _sha256_text(task_context)
        strategy_trace["final_task_context_chars"] = len(task_context or "")
        strategy_trace["final_task_context_blocks"] = _context_block_headers(task_context)
        strategy_trace["strategy_block_in_task_context"] = strategy_block in (task_context or "")
        try:
            p1_sidecar.record_strategy(
                input_snapshot=input_snap,
                strategy=decision.strategy,
                constraint_block=strategy_block,
                strategy_block_sha256=strategy_block_sha,
            )
        except Exception as e:
            try:
                p1_sidecar.note_error("record_strategy", e)
            except Exception:
                pass

        writer_tone = (agent_req.tone or "").strip() or DIRECT_TONE_PLACEHOLDER
        results: List[AgentGeneratedTopicWithContents] = []
        # 统一 Writer 核：默认读全局唯一正文 Prompt；入口差异走 task_context，不复制 Prompt。
        prompt_path = agent_req.prompt_template_path or DEFAULT_CONTENT_PROMPT_PATH
        content_traces: List[Dict[str, Any]] = []
        prompt_template_sha = _sha256_file(prompt_path)
        # 写稿只执行**用户确认的那一个选题**（Direct 阶段恒为 1 个）。
        confirmed_topics = [confirmed_topic]
        for idx, topic in enumerate(confirmed_topics):
            req = ContentGenerateRequest(
                topic=topic.title,
                reason=topic.reason,
                audience=agent_req.audience,
                tone=writer_tone,
                count=agent_req.content_count_per_topic,
                audience_insights=insights_text,
                task_context=task_context,
                prompt_template_path=prompt_path,
            )
            # 与实际调用同源的 Prompt 渲染（阶段 A 追溯性证据）
            actual_prompt = render_prompt(req)
            prompt_sha = _sha256_text(actual_prompt)
            suffix = "" if len(confirmed_topics) == 1 else f"_{idx}"
            _write_text_artifact(run_id, f"04_writer_prompt{suffix}.txt", actual_prompt)
            _write_text_artifact(
                run_id,
                f"04_writer_prompt{suffix}.json",
                json.dumps(
                    {
                        "task_id": task_id,
                        "research_run_id": research_run_id,
                        "writer_run_id": run_id,
                        "content_index": idx,
                        "topic": topic.title,
                        "reason": topic.reason,
                        "audience": agent_req.audience,
                        "tone": writer_tone,
                        "prompt_template_path": prompt_path,
                        "prompt_template_sha256": prompt_template_sha,
                        "writer_prompt_sha256": prompt_sha,
                        "writer_prompt_chars": len(actual_prompt),
                        "writer_prompt_estimated_tokens": _estimate_tokens(actual_prompt),
                        "material_block_chars": len(ammo_pack.content_material_block),
                        "audience_block_chars": len(ammo_pack.audience_insight_block),
                        "material_block_sha256": _sha256_text(
                            ammo_pack.content_material_block
                        ),
                        "audience_block_sha256": _sha256_text(
                            ammo_pack.audience_insight_block
                        ),
                        "strategy_block_sha256": strategy_block_sha,
                        "strategy_block_in_prompt": strategy_block in actual_prompt,
                        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            try:
                prompt_rel = f"data/debug/runs/{run_id}/04_writer_prompt{suffix}.txt"
                header_idx = actual_prompt.find("【Direct 表达策略")
                excerpt = (
                    actual_prompt[header_idx : header_idx + 400]
                    if header_idx >= 0
                    else ""
                )
                p1_sidecar.record_writer(
                    writer_prompt_path=prompt_rel,
                    writer_prompt_sha256=prompt_sha,
                    writer_prompt_chars=len(actual_prompt),
                    strategy_block_sha256=strategy_block_sha,
                    strategy_block_in_prompt=strategy_block in actual_prompt,
                    prompt_excerpt_strategy_header=excerpt,
                )
            except Exception as e:
                try:
                    p1_sidecar.note_error("record_writer", e)
                except Exception:
                    pass
            t0 = time.perf_counter()
            content_result = generate_contents(req)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            # 稿件标题必须与用户确认的标题**完全一致** —— Writer 不得自行改写。
            # Prompt 层已要求（见 content_generation_prompt.txt 的标题约束），
            # 此处做确定性兜底，避免 LLM 偶发改写导致标题与确认选题脱节。
            title_overridden = False
            for c in content_result.contents:
                if c.title != topic.title:
                    c.title = topic.title
                    title_overridden = True
            content_traces.append(
                {
                    "content_index": idx,
                    "topic": topic.title,
                    "topic_source": "user_confirmed",
                    "title_overridden_to_confirmed": title_overridden,
                    "tone": writer_tone,
                    "prompt_template_path": prompt_path,
                    "prompt_template_sha256": prompt_template_sha,
                    "writer_prompt_sha256": prompt_sha,
                    "writer_prompt_chars": len(actual_prompt),
                    "strategy_block_sha256": strategy_block_sha,
                    "strategy_block_in_prompt": strategy_block in actual_prompt,
                    "task_context_has_strategy": "【Direct 表达策略" in (task_context or ""),
                    "strategy_genre": decision.strategy.genre,
                    "strategy_stance": decision.strategy.stance,
                    "content_type": (
                        content_result.contents[0].content_type
                        if content_result.contents
                        else ""
                    ),
                    "elapsed_ms": elapsed_ms,
                }
            )
            results.append(
                AgentGeneratedTopicWithContents(topic=topic, contents=content_result.contents)
            )

        strategy_trace["content_request_traces"] = content_traces
        strategy_trace["pipeline_run_id"] = run_id
        # R-3 修复：策略快照在内容追踪齐全之后统一落盘，保证磁盘产物完整稳定
        save_stage("02b_expression_strategy", strategy_trace, run_id=run_id)
        response = AgentRunResponse(
            analysis_summary=analysis_result.summary,
            top_keywords=analysis_result.top_keywords,
            top_tags=analysis_result.top_tags,
            title_patterns=analysis_result.title_patterns,
            insight_points=analysis_result.insight_points,
            results=results,
            audience_insights=insights_text or "",
        )
        save_stage("03_agent_generated", response, run_id=run_id)
        return response, strategy_trace
    finally:
        # P1-1B.1：正常/异常退出均尝试 flush；flush 失败不得覆盖业务异常
        try:
            sc_path = p1_sidecar.flush()
            if sc_path is not None:
                strategy_trace["p1_research_sidecar_path"] = str(sc_path).replace("\\", "/")
            elif p1_sidecar.observation_errors:
                strategy_trace["p1_research_sidecar_error"] = (
                    p1_sidecar.observation_errors[-1][:300]
                )
        except Exception as _flush_exc:
            try:
                strategy_trace["p1_research_sidecar_error"] = (
                    f"{type(_flush_exc).__name__}:{_flush_exc}"
                )
            except Exception:
                pass


def _serialize_agent_response(resp: Any) -> Dict[str, Any]:
    if hasattr(resp, "model_dump"):
        return resp.model_dump(mode="json")
    return dict(resp or {})


async def run_direct_writer(
    task_id: str,
    *,
    audience: str = "大学生女性",
    tone: str = DIRECT_DEFAULT_TONE,
    topic_count: int = 1,
    content_count_per_topic: int = 1,
    force: bool = False,
    enable_external_research: bool = True,
    creator_experience: Optional[str] = None,
) -> Dict[str, Any]:
    """Direct 写稿入口（async 包装层）。

    实际编排在 `run_direct_writer_sync`（同步）中执行，通过
    `asyncio.to_thread` 放到工作线程，**不阻塞 FastAPI 事件循环**。

    为什么需要这一层：外部事实研究是同步阻塞调用（实测 20–40 秒）。
    本函数体内原本没有任何 await，包到线程里不改变任何并发语义。
    """
    import asyncio

    return await asyncio.to_thread(
        run_direct_writer_sync,
        task_id,
        audience=audience,
        tone=tone,
        topic_count=topic_count,
        content_count_per_topic=content_count_per_topic,
        force=force,
        enable_external_research=enable_external_research,
        creator_experience=creator_experience,
    )


def run_direct_writer_sync(
    task_id: str,
    *,
    audience: str = "大学生女性",
    tone: str = DIRECT_DEFAULT_TONE,
    topic_count: int = 1,
    content_count_per_topic: int = 1,
    force: bool = False,
    enable_external_research: bool = True,
    creator_experience: Optional[str] = None,
) -> Dict[str, Any]:
    """
    angle_confirmed → Writer。
    - 失败保留确认态与已有成功稿（除非 force 且成功覆盖）。
    - 成功写入 writer_result，stage=done。
    - 写稿后附带未确认个人经历提示（不阻断）。

    topic_count：保留参数仅为 API 契约兼容。写稿阶段的选题唯一来源是
    用户确认的快照（恒为 1 个），二次 LLM 选题生成已移除，该参数不再影响行为。
    候选选题生成阶段的数量由机会分析独立控制（≤3），与本参数无关。
    """
    rec = load_task(task_id)
    if not rec:
        raise DirectWriterError("task_not_found", "Direct 任务不存在或 id 无效")

    if creator_experience is not None:
        rec["creator_experience"] = (creator_experience or "").strip()
        save_task(rec)

    stage = rec.get("stage") or ""
    if stage not in ("angle_confirmed", "writing", "done"):
        raise DirectWriterError(
            "invalid_stage",
            f"当前阶段 {stage} 不能写稿（需先确认选题）。",
            task=_public_from_rec(rec),
        )
    if stage != "angle_confirmed" and not force:
        # done/writing：已有成功结果则直接返回，避免无条件覆盖
        if rec.get("writer_result") and rec.get("writer_status") == "succeeded":
            return {
                "task": _public_from_rec(rec),
                "writer_result": rec.get("writer_result"),
                "writer_status": rec.get("writer_status"),
                "writer_error": rec.get("writer_error"),
                "writer_input_trace": rec.get("writer_input_trace"),
                "experience_confirmation": rec.get("experience_confirmation"),
                "delivery_diag_status": rec.get("delivery_diag_status"),
                "reused_existing": True,
            }
        if stage == "done" and not force:
            raise DirectWriterError(
                "already_written",
                "本任务已有写稿结果；如需重写请显式 force。",
                task=_public_from_rec(rec),
            )

    if not isinstance(rec.get("angle_snapshot"), dict):
        raise DirectWriterError(
            "not_confirmed",
            "缺少 angle_snapshot，不能写稿。",
            task=_public_from_rec(rec),
        )

    try:
        _run_id, raw_items, _payload = load_task_bound_items(rec)
    except DirectTaskInsightsError as e:
        raise DirectWriterError(e.code, e.message, task=_public_from_rec(rec)) from e

    notes = items_to_note_items(raw_items)
    if not notes:
        raise DirectWriterError(
            "empty_result",
            "当前任务没有可写入稿的研究材料。",
            task=_public_from_rec(rec),
        )

    try:
        agent_req = build_agent_request_for_direct_task(
            rec,
            notes=notes,
            audience=audience,
            tone=tone,
            topic_count=topic_count,
            content_count_per_topic=content_count_per_topic,
        )
    except DirectWriterError:
        raise
    except Exception as e:
        raise DirectWriterError(
            "request_build_failed",
            f"组装 Writer 请求失败：{e}",
            task=_public_from_rec(rec),
        ) from e

    from app.services.creator_experience_utils import coerce_allow_fictional_experience

    creator_exp = (rec.get("creator_experience") or "").strip()
    allow_f = coerce_allow_fictional_experience(
        rec.get("allow_fictional_experience"), default=True
    )
    # 输入痕迹（案例报告用；不含完整 notes 全文以控体积，保留摘要）
    input_trace = {
        "material_source": "items",
        "run_id": rec.get("run_id"),
        "task_id": rec.get("task_id"),
        "note_count": len(notes),
        "note_titles": [n.title for n in notes[:12]],
        "research_subject": agent_req.research_subject,
        "task_goal": agent_req.task_goal,
        "content_angle": agent_req.content_angle,
        "account_id": agent_req.account_id,
        "creator_experience": creator_exp[:1500],
        "allow_fictional_experience": allow_f,
        "selected_opportunity_snapshot": agent_req.selected_opportunity_snapshot.model_dump(mode="json")
        if agent_req.selected_opportunity_snapshot
        else None,
        "aligned_intent_context": (agent_req.aligned_intent_context or "")[:2500],
        "audience": agent_req.audience,
        "tone": agent_req.tone,
        "topic_count": agent_req.topic_count,
        "content_count_per_topic": agent_req.content_count_per_topic,
        "enable_external_research": bool(enable_external_research),
        # CreatorReference：本次实际使用的外部参考档案（id + 版本）。
        "creator_reference_profile_id": agent_req.creator_reference_profile_id,
        "creator_reference_version": agent_req.creator_reference_version,
        "writer_opportunity_block_saved": (rec.get("angle_snapshot") or {}).get(
            "writer_opportunity_block"
        )
        or "",
        "prompt_authenticity_notes": [
            "content_generation_prompt: 区分创作者经历 / 他人线索 / 共情表达",
            "writing_ammo: 他人经历不改写成亲身故事",
            "direct: 注入第一人称与经历边界 + 可选创作者经历块",
            "direct_s2: topics 后注入 Expression Strategy 约束块",
        ],
        "expression_strategy": None,
    }

    rec["stage"] = "writing"
    rec["writer_error"] = None
    rec["writer_input_trace"] = input_trace
    save_task(rec)

    from app.services.delivery_coverage_diag import DIAG_STATUS_UNAVAILABLE

    try:
        resp, strategy_trace = run_direct_content_pipeline(
            agent_req,
            creator_experience=creator_exp,
            allow_fictional_experience=allow_f,
            task_id=str(rec.get("task_id") or task_id),
            research_run_id=str(rec.get("run_id") or ""),
            enable_external_research=bool(enable_external_research),
        )
        payload = _serialize_agent_response(resp)
        # 一等字段：从 strategy_trace 取出后 pop，避免进入 writer_input_trace
        diag_status = str(
            strategy_trace.pop("delivery_diag_status", DIAG_STATUS_UNAVAILABLE)
            or DIAG_STATUS_UNAVAILABLE
        )
        input_trace["expression_strategy"] = strategy_trace
        # 刷新 store 中的 trace（含策略）
        rec = load_task(task_id) or rec
        rec["writer_input_trace"] = input_trace
        rec["delivery_diag_status"] = diag_status
        _append_writer_run_summary(rec, strategy_trace)
        save_task(rec)
    except Exception as e:
        # 失败：回到 angle_confirmed，保留旧成功稿与确认
        rec = load_task(task_id) or rec
        rec["stage"] = "angle_confirmed"
        rec["writer_status"] = "failed"
        rec["writer_error"] = str(e) or "writer failed"
        # 不清除已有 writer_result / experience_confirmation / delivery_diag_status
        save_task(rec)
        raise DirectWriterError(
            "writer_failed",
            f"写稿失败：{e}",
            task=_public_from_rec(rec),
        ) from e

    exp_confirm = build_experience_confirmation(
        payload, creator_experience=creator_exp
    )

    rec = load_task(task_id) or rec
    rec["writer_result"] = payload
    rec["writer_status"] = "succeeded"
    rec["writer_error"] = None
    rec["writer_completed_at"] = _utc_now()
    rec["experience_confirmation"] = exp_confirm
    rec["stage"] = "done"
    # 若上一 save 已写入则保留；兜底保证成功路径必有字段
    if not rec.get("delivery_diag_status"):
        rec["delivery_diag_status"] = DIAG_STATUS_UNAVAILABLE
    save_task(rec)

    return {
        "task": _public_from_rec(rec),
        "writer_result": payload,
        "writer_status": "succeeded",
        "writer_error": None,
        "writer_input_trace": input_trace,
        "experience_confirmation": exp_confirm,
        "delivery_diag_status": rec.get("delivery_diag_status"),
        "reused_existing": False,
    }


def get_direct_writer_result(task_id: str) -> Dict[str, Any]:
    rec = load_task(task_id)
    if not rec:
        raise DirectWriterError("task_not_found", "Direct 任务不存在或 id 无效")
    return {
        "task": _public_from_rec(rec),
        "writer_result": rec.get("writer_result"),
        "writer_status": rec.get("writer_status"),
        "writer_error": rec.get("writer_error"),
        "writer_input_trace": rec.get("writer_input_trace"),
        "writer_completed_at": rec.get("writer_completed_at"),
        "experience_confirmation": rec.get("experience_confirmation"),
        "delivery_diag_status": rec.get("delivery_diag_status"),
    }


def _pending_sentences(conf: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(conf, dict):
        return []
    return [str(s).strip() for s in (conf.get("sentences") or []) if str(s or "").strip()]


def apply_experience_actions(
    task_id: str,
    actions: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    对待确认经历句执行 confirm / edit / delete，写回当前 task 的 writer_result。
    不调用 Writer LLM；处理后用现有检测器重扫提示。
    """
    rec = load_task(task_id)
    if not rec:
        raise DirectWriterError("task_not_found", "Direct 任务不存在或 id 无效")

    if not rec.get("writer_result") or rec.get("writer_status") != "succeeded":
        raise DirectWriterError(
            "no_writer_result",
            "当前任务没有可处理的成功稿件。",
            task=_public_from_rec(rec),
        )

    if not actions:
        raise DirectWriterError(
            "empty_actions",
            "未提供任何处理动作。",
            task=_public_from_rec(rec),
        )

    conf = rec.get("experience_confirmation") if isinstance(rec.get("experience_confirmation"), dict) else {}
    pending = _pending_sentences(conf)
    pending_norm = {s: s for s in pending}
    # 也允许对已在正文中的原句操作（按精确字符串匹配 pending 列表）
    accepted = [
        str(x)
        for x in (conf.get("accepted_sentences") or [])
        if str(x or "").strip()
    ]
    resolution_log = list(conf.get("resolution_log") or [])
    writer_result = rec.get("writer_result")
    if not isinstance(writer_result, dict):
        raise DirectWriterError(
            "invalid_writer_result",
            "稿件结构损坏，无法处理经历确认。",
            task=_public_from_rec(rec),
        )

    # 在内存中处理；成功后再整体 save，失败不写盘
    working = writer_result
    applied: List[Dict[str, Any]] = []

    for raw in actions:
        if not isinstance(raw, dict):
            raise DirectWriterError(
                "invalid_action",
                "动作格式无效。",
                task=_public_from_rec(rec),
            )
        sentence = str(raw.get("sentence") or "").strip()
        action = str(raw.get("action") or "").strip().lower()
        replacement = raw.get("replacement")
        if replacement is not None:
            replacement = str(replacement)

        if not sentence:
            raise DirectWriterError(
                "missing_sentence",
                "缺少待处理句子。",
                task=_public_from_rec(rec),
            )
        if action not in ("confirm", "edit", "delete"):
            raise DirectWriterError(
                "invalid_action",
                f"不支持的动作：{action}（仅 confirm/edit/delete）",
                task=_public_from_rec(rec),
            )

        # 必须是当前待确认列表中的句子（防乱改正文任意片段）
        matched = pending_norm.get(sentence)
        if matched is None:
            # 宽松：允许空白差异
            for p in pending:
                if p.replace(" ", "") == sentence.replace(" ", ""):
                    matched = p
                    break
        if matched is None:
            raise DirectWriterError(
                "sentence_not_pending",
                "该句子不在当前待确认列表中，无法处理。",
                task=_public_from_rec(rec),
            )

        if action == "confirm":
            if matched not in accepted:
                accepted.append(matched)
            resolution_log.append(
                {
                    "action": "confirm",
                    "sentence": matched,
                    "replacement": None,
                    "at": _utc_now(),
                }
            )
            applied.append({"action": "confirm", "sentence": matched})
        elif action == "edit":
            new_text = (replacement or "").strip()
            if not new_text:
                raise DirectWriterError(
                    "missing_replacement",
                    "修改表达时必须提供 replacement。",
                    task=_public_from_rec(rec),
                )
            working = apply_sentence_change_to_writer_result(
                working, old_sentence=matched, new_sentence=new_text
            )
            resolution_log.append(
                {
                    "action": "edit",
                    "sentence": matched,
                    "replacement": new_text,
                    "at": _utc_now(),
                }
            )
            applied.append(
                {"action": "edit", "sentence": matched, "replacement": new_text}
            )
        else:  # delete
            working = apply_sentence_change_to_writer_result(
                working, old_sentence=matched, new_sentence=None
            )
            resolution_log.append(
                {
                    "action": "delete",
                    "sentence": matched,
                    "replacement": None,
                    "at": _utc_now(),
                }
            )
            applied.append({"action": "delete", "sentence": matched})

        # 从本地 pending 去掉已处理项，便于同请求内连续处理多句
        pending = [p for p in pending if p != matched]
        pending_norm = {s: s for s in pending}

    creator_exp = (rec.get("creator_experience") or "").strip()
    new_conf = build_experience_confirmation(
        working,
        creator_experience=creator_exp,
        accepted_sentences=accepted,
        resolution_log=resolution_log,
    )

    # 原子写回：仅在全部动作成功后保存
    rec = load_task(task_id) or rec
    # 防并发覆盖：仍要求有成功稿
    if not rec.get("writer_result") or rec.get("writer_status") != "succeeded":
        raise DirectWriterError(
            "no_writer_result",
            "保存前稿件状态已变化，已中止写入。",
            task=_public_from_rec(rec),
        )
    rec["writer_result"] = working
    rec["experience_confirmation"] = new_conf
    rec["writer_error"] = None
    try:
        save_task(rec)
    except Exception as e:
        raise DirectWriterError(
            "save_failed",
            f"保存失败：{e}",
            task=_public_from_rec(rec),
        ) from e

    return {
        "task": _public_from_rec(rec),
        "writer_result": working,
        "writer_status": rec.get("writer_status"),
        "writer_error": None,
        "writer_input_trace": rec.get("writer_input_trace"),
        "writer_completed_at": rec.get("writer_completed_at"),
        "experience_confirmation": new_conf,
        "delivery_diag_status": rec.get("delivery_diag_status"),
        "applied_actions": applied,
        "reused_existing": False,
    }
