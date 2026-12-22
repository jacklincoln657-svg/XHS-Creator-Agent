# -*- coding: utf-8 -*-
"""外部事实核验：选题研究会话内的外部事实研究编排。

阶段 2：
  · 显式 API 触发 assess-and-run（不耦合 sync-run-materials）
  · 结果只写入 research_session，不写 handoff
  · 同指纹幂等；material-chat 只读缓存
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.external_facts import (
    DECISION_REQUIRED,
    DECISION_SKIP,
    DECISION_USEFUL,
    FACT_STATUS_SUPPORTED,
    ExternalFactBlock,
    ExternalFactItem,
    ResearchNeedAssessmentResult,
)
from app.services.external_research_service import (
    detect_trigger,
    generate_claims,
    run_external_research,
)
from app.services.research_need_assessment import (
    assess_research_need,
    normalize_targets_to_claims,
    summarize_existing_facts,
)

STATUS_IDLE = "idle"
STATUS_ASSESSING = "assessing"
STATUS_SKIPPED = "skipped"
STATUS_COMPLETED = "completed"
STATUS_PARTIAL = "partial"
STATUS_BUDGET_EXHAUSTED = "budget_exhausted"
STATUS_FAILED = "failed"
STATUS_ASSESSMENT_FAILED = "assessment_failed"
# ⚠️ **2026-12-02（成本优化）**：只判定、未联网。
# ⚠️ 这是**中间轮**用的状态：判定结果已落 session（供用户看），
#    但**没有**任何外部材料被采集（`external_fact_block` 不变）。
STATUS_ASSESSED_ONLY = "assessed_only"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def external_research_enabled() -> bool:
    """外部事实研究总开关（**唯一判定入口**）。

    ⚠️ **2026-12-02（E2 修 2）**：此前 `settings.external_research_enabled`
    是**死开关**（定义后零引用者）⇒ 运维以为设了就能关，实际一直在跑。
    ⇒ 现在它**真正生效**：显式关闭 ⇒ 外部研究**不跑**，并**如实返回 `skipped`**。

    ⚠️ 默认 **True** —— 保持「接线前」的实际行为。
    ⚠️ 读取失败（配置异常）⇒ 视为**开启**（宁可多跑一次外部研究，
       也不要静默把用户要的研究内容吞掉）。
    """
    try:
        from app.core.config import settings

        return bool(settings.external_research_enabled)
    except Exception:  # noqa: BLE001 —— 配置读不到 ⇒ 保守放开
        return True


def _confirmed_direction_of(session: Dict[str, Any]) -> str:
    """取用户**已确认**的写作方向（标题 + 切入）。

    ⚠️ **2026-12-02**：判定外部源需求时，**必须**知道用户真正要写哪个方向。
       此前只看 `research_brief.content_angle`（泛的旧角度）⇒ 判出来的核验目标不准。

    ⚠️ 来源**只用既有字段**：`intent_pack.confirmed_title` / `confirmed_angle`
       （用户在方向卡上敲定的方向，已持久化）—— **不新增字段**、**不解析展示文本**。
    """
    pack = session.get("intent_pack")
    pack = pack if isinstance(pack, dict) else {}
    title = str(pack.get("confirmed_title") or "").strip()
    angle = str(pack.get("confirmed_angle") or "").strip()
    parts = [x for x in (title, angle) if x]
    return "；".join(parts)


def _brief_fingerprint_parts(brief: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    b = brief if isinstance(brief, dict) else {}
    keys = (
        "subject",
        "domain",
        "task_goal",
        "content_angle",
        "search_keywords",
        "relevance_terms",
        "exclude_terms",
    )
    return {k: b.get(k) for k in keys}


def _material_fingerprint_parts(session: Dict[str, Any]) -> Dict[str, Any]:
    refs = session.get("material_refs") or {}
    note_ids = sorted(str(x) for x in (refs.get("note_ids") or []) if str(x).strip())
    run_ids = sorted(str(x) for x in (refs.get("run_ids") or []) if str(x).strip())
    rid = str(refs.get("run_id") or "").strip()
    if rid and rid not in run_ids:
        run_ids = sorted(set(run_ids) | {rid})
    return {"note_ids": note_ids, "run_ids": run_ids}


def compute_research_context_fingerprint(session: Dict[str, Any]) -> str:
    """ResearchBrief 实质内容 + 当前材料版本 → 稳定指纹。"""
    payload = {
        "brief": _brief_fingerprint_parts(session.get("research_brief")),
        "materials": _material_fingerprint_parts(session),
        "goal": str(session.get("user_goal_raw") or "").strip(),
        # ⚠️ **2026-12-02**：确认方向进指纹 ⇒ 用户改了方向 ⇒ 判定重跑。
        "confirmed_direction": _confirmed_direction_of(session),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _collect_material_signals(session: Dict[str, Any]) -> Tuple[List[str], List[str], str]:
    """从 session 材料抽主张/线索/标题摘要（轻量，失败则空）。"""
    claims: List[str] = []
    leads: List[str] = []
    titles: List[str] = []
    try:
        from app.services.research import handoff_store
        from app.services.note_bundle_store import load_body_analysis, load_bundle

        refs = session.get("material_refs") or {}
        note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
        run_ids = [str(x).strip() for x in (refs.get("run_ids") or []) if str(x).strip()]
        rid = str(refs.get("run_id") or "").strip()
        if rid and rid not in run_ids:
            run_ids.append(rid)
        by_id: Dict[str, Dict[str, Any]] = {}
        for run_id in run_ids:
            items, err = handoff_store._load_run_items_indexed(run_id)
            if err:
                continue
            for row in items:
                nid = str(row.get("_note_id") or "").strip()
                if nid:
                    by_id[nid] = row
        ordered = note_ids[:] if note_ids else list(by_id.keys())
        for nid in ordered[:12]:
            row = by_id.get(nid) or {}
            title = str(row.get("title") or "").strip()
            if title:
                titles.append(title)
            bundle = load_bundle(nid)
            ba = load_body_analysis(nid) if nid else None
            if ba is None and bundle is not None:
                ba = getattr(bundle, "body_analysis", None)
            if ba is not None:
                for c in list(getattr(ba, "claims", None) or [])[:6]:
                    text = str(getattr(c, "text", "") or "").strip()
                    if text:
                        claims.append(text)
            for key in ("audience_signals", "disputes", "dislikes"):
                for item in list(row.get(key) or [])[:2]:
                    t = str(item).strip()
                    if t:
                        leads.append(t)
    except Exception:
        pass
    return claims, leads, "；".join(titles[:6])


def _load_existing_block(session: Dict[str, Any]) -> Optional[ExternalFactBlock]:
    raw = session.get("external_fact_block")
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        return ExternalFactBlock.model_validate(raw)
    except Exception:
        return None


FACT_BLOCK_CONTEXT_FINGERPRINT_KEY = "fact_block_context_fingerprint"


def _block_context_fingerprint(block: Optional[ExternalFactBlock]) -> str:
    """读取块级研究上下文戳；无戳记返回空串（旧数据 → 不继承）。"""
    if block is None:
        return ""
    meta = getattr(block, "research_meta", None) or {}
    if not isinstance(meta, dict):
        return ""
    return str(meta.get(FACT_BLOCK_CONTEXT_FINGERPRINT_KEY) or "").strip()


def _merge_fact_blocks(
    *,
    previous: Optional[ExternalFactBlock],
    fresh: ExternalFactBlock,
    active_claims: Sequence[str],
    same_context: bool = False,
    context_fingerprint: str = "",
) -> ExternalFactBlock:
    """合并新旧 FactBlock：items 按既有规则；findings/advice 按块戳 same_context。

    same_context 必须由调用方用「previous 块戳 vs 当前 fp」计算；
    **禁止**用 session.external_research_context_fingerprint 代替。
    """
    active = {str(c).strip().casefold() for c in active_claims if str(c).strip()}
    kept: List[ExternalFactItem] = []
    if previous and previous.items:
        for item in previous.items:
            claim = (item.claim or "").strip()
            if not claim:
                continue
            if item.status != FACT_STATUS_SUPPORTED:
                continue
            # 仍出现在本轮核验目标中，或与某目标高度重叠（子串）
            cf = claim.casefold()
            still = cf in active or any(cf in a or a in cf for a in active if len(a) >= 6)
            if still:
                kept.append(item)

    seen = {(i.claim or "").strip().casefold() for i in kept}
    for item in list(fresh.items or []):
        key = (item.claim or "").strip().casefold()
        if not key:
            continue
        if key in seen:
            # 新结果覆盖同主张旧条
            kept = [x for x in kept if (x.claim or "").strip().casefold() != key]
        kept.append(item)
        seen.add(key)

    fresh_findings = list(fresh.content_findings or [])
    if fresh_findings:
        merged_findings = fresh_findings
    elif same_context and previous and list(previous.content_findings or []):
        merged_findings = list(previous.content_findings)
    else:
        merged_findings = []

    fresh_advice = str(fresh.research_advice or "").strip()
    if fresh_advice:
        merged_advice = fresh_advice
    elif same_context and previous:
        merged_advice = str(previous.research_advice or "").strip()
    else:
        merged_advice = ""

    meta = dict(fresh.research_meta or {})
    meta["merged_from_previous"] = bool(
        previous and (previous.items or previous.content_findings)
    )
    # 成功写出的新块打块级上下文戳（与块同生命周期）
    fp = str(context_fingerprint or "").strip()
    if fp:
        meta[FACT_BLOCK_CONTEXT_FINGERPRINT_KEY] = fp

    return ExternalFactBlock(
        status=fresh.status,
        items=kept,
        content_findings=merged_findings,
        research_advice=merged_advice,
        research_meta=meta,
        triggered_by=fresh.triggered_by,
        budget_used=fresh.budget_used,
    )


def _map_block_status_to_session(block: ExternalFactBlock) -> str:
    st = (block.status or "").strip()
    if st in (
        STATUS_COMPLETED,
        STATUS_PARTIAL,
        STATUS_BUDGET_EXHAUSTED,
        STATUS_FAILED,
        STATUS_SKIPPED,
    ):
        return st
    return STATUS_PARTIAL


def build_discussion_external_facts_block(block: Optional[ExternalFactBlock]) -> str:
    """material-chat 用外部材料：compose 共享 Finding/items 边界 + 讨论向导语。"""
    if block is None:
        return ""
    has_items = bool(block.items)
    has_findings = bool(block.content_findings)
    if not has_items and not has_findings:
        return ""
    from app.services.material_blocks import (
        DEFAULT_EXTERNAL_BLOCK_BUDGET,
        compose_external_reference_material,
    )

    body = compose_external_reference_material(
        block, for_writer=False, budget=DEFAULT_EXTERNAL_BLOCK_BUDGET
    )
    if not body.strip():
        return ""
    header = (
        "【外部研究材料（公开来源；供选题讨论，不是定稿指令）】\n"
        "以下来自网页核验/内容发现，已按证据强度分段。"
        "讨论时可引用「有效已支持 / 已获支持」的结论；"
        "对 partial / conflicting / unverified / contradicted / 伪 supported："
        "可以讨论证据不足与待核实点，**不得说成已经核实的事实**，"
        "也不得编造来源中没有的细节。\n"
    )
    return header + body


def assess_and_run_for_session(
    session: Dict[str, Any],
    *,
    force: bool = False,
    llm: Optional[Any] = None,
    run_research: bool = True,
) -> Dict[str, Any]:
    """执行一次外部事实核验编排，返回需 patch 进 session 的字段字典。

    幂等：指纹未变且已有终态结果且 force=False → 直接返回缓存，不调 LLM/联网。

    ⚠️ **2026-12-02（E2 修 2）**：总开关在此**真正生效**。
       此前 `settings.external_research_enabled` 是**死开关**（定义后零引用者）
       ⇒ 运维以为设了就能关，实际外部研究一直在跑。
       ⇒ 现在显式关闭时**如实返回 `skipped`**，不调 LLM/联网。

    ⚠️ **2026-12-02（成本优化）**：`run_research=False` ⇒ **只判定，不联网**。
       - 判定（1 次 LLM，实测 ~7 秒）与联网（实测 ~165 秒）成本差 20 倍 ⇒ 分开可控。
       - 中间轮（第一/二/三轮）用这个模式：把「这轮需不需要外部核验、要核验什么」
         展示给用户，**不**付联网成本。
       - 写稿轮自动跑完整流程（判定 + 联网）。
       - ⚠️ `run_research=False` 时**不产生** `external_fact_block`（不落任何外部材料）。
    """
    fp = compute_research_context_fingerprint(session)
    prev_fp = str(session.get("external_research_context_fingerprint") or "")
    prev_status = str(session.get("external_research_status") or STATUS_IDLE)

    # ⚠️ 总开关：显式关闭 ⇒ 不跑外部研究（**如实告知**，不静默）
    if not external_research_enabled():
        return {
            "external_research_status": STATUS_SKIPPED,
            "external_research_assessment": session.get("external_research_assessment"),
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": False,
            "external_research_error": "disabled_by_config",
        }

    terminal = {
        STATUS_SKIPPED,
        STATUS_COMPLETED,
        STATUS_PARTIAL,
        STATUS_BUDGET_EXHAUSTED,
        STATUS_FAILED,
        STATUS_ASSESSMENT_FAILED,
    }
    # ⚠️ **2026-12-02（成本优化）**：只判定模式的幂等处理。
    #
    # `assessed_only` 表示「判定过了，但**没联网**」。
    # · 只判定模式重复调用（同指纹）⇒ 幂等命中（不重复付 7 秒判定成本）。
    # · **要联网**时 ⇒ `assessed_only` **不算**终态 ⇒ 必须真的去跑
    #   （否则中间轮判定过就永远不联网了）。
    if not run_research:
        terminal = terminal | {STATUS_ASSESSED_ONLY}

    if (
        not force
        and prev_fp
        and prev_fp == fp
        and prev_status in terminal
    ):
        return {
            "external_research_status": prev_status,
            "external_research_assessment": session.get("external_research_assessment"),
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": session.get("external_research_updated_at")
            or _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": True,
        }

    brief = session.get("research_brief") if isinstance(session.get("research_brief"), dict) else {}
    topic = str(brief.get("subject") or session.get("user_goal_raw") or "").strip()
    angle = str(brief.get("content_angle") or "").strip()
    confirmed_direction = _confirmed_direction_of(session)
    task_goal = str(brief.get("task_goal") or "").strip()
    creation_goal = str(brief.get("creation_goal") or "").strip()
    research_request = str(brief.get("research_request") or "").strip()
    material_claims, comment_leads, material_summary = _collect_material_signals(session)
    existing = _load_existing_block(session)
    existing_text, _resolved, open_gaps = summarize_existing_facts(existing)
    trigger_hits = detect_trigger(topic, angle, task_goal)

    assessment = assess_research_need(
        topic=topic,
        angle=angle,
        confirmed_direction=confirmed_direction,
        task_goal=task_goal,
        creation_goal=creation_goal,
        research_request=research_request,
        material_summary=material_summary,
        material_claims=material_claims,
        comment_leads=comment_leads,
        existing_facts_text=existing_text,
        open_gaps=open_gaps,
        trigger_hint=trigger_hits,
        llm=llm,
    )

    assessment_dump = assessment.model_dump(mode="json")
    assessment_dump["trigger_hint"] = list(trigger_hits)
    assessment_dump["assessed_at"] = _utc_now()

    if not assessment.ok:
        return {
            "external_research_status": STATUS_ASSESSMENT_FAILED,
            "external_research_assessment": assessment_dump,
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": False,
        }

    decision = (assessment.decision or "").upper()
    if decision == DECISION_SKIP:
        return {
            "external_research_status": STATUS_SKIPPED,
            "external_research_assessment": assessment_dump,
            # SKIP 不清除历史事实块（可能来自上一指纹）；但指纹已更新
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": False,
        }

    if decision not in (DECISION_REQUIRED, DECISION_USEFUL):
        assessment_dump["ok"] = False
        assessment_dump["error"] = f"unexpected_decision:{decision}"
        return {
            "external_research_status": STATUS_ASSESSMENT_FAILED,
            "external_research_assessment": assessment_dump,
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": False,
        }

    claims = normalize_targets_to_claims(assessment.research_targets)
    claims_source = "assessment"
    content_directions = list(getattr(assessment, "content_directions", None) or [])
    if content_directions:
        assessment_dump["content_directions_pending"] = True
        assessment_dump["content_direction_count"] = len(content_directions)

    # ⚠️ **2026-12-02（成本优化）**：只判定模式 ⇒ **到此为止，不联网**。
    #
    # ⚠️ 为什么在 claims 归一化**之后**才返回：
    #   判定结果里带 `research_targets` / `content_directions` ——
    #   这正是要展示给用户看的东西（「这轮要核验什么」）。
    #   ⇒ 必须在 claims/directions 都算出来之后才返回。
    #
    # ⚠️ `external_fact_block` **保持原值**（不清、不改）——
    #   中间轮没有联网 ⇒ 没有任何新外部材料可写。
    if not run_research:
        assessment_dump["research_executed"] = False
        assessment_dump["assess_only"] = True
        if claims:
            assessment_dump["claims_source"] = claims_source
            assessment_dump["normalized_claims"] = claims
        if content_directions and not claims:
            assessment_dump["claims_source"] = "none_content_directions_only"
        return {
            "external_research_status": STATUS_ASSESSED_ONLY,
            "external_research_assessment": assessment_dump,
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": False,
        }

    if not claims and not content_directions:
        claims = generate_claims(
            topic=topic,
            angle=angle,
            task_goal=task_goal,
            material_claims=material_claims,
            comment_leads=comment_leads,
            llm=llm,
        )
        claims_source = "generate_claims_fallback"
        assessment_dump["claims_fallback"] = True

    if not claims and not content_directions:
        return {
            "external_research_status": STATUS_FAILED,
            "external_research_assessment": assessment_dump,
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": False,
            "external_research_error": "no_claims_or_directions",
        }

    if claims:
        assessment_dump["claims_source"] = claims_source
        assessment_dump["normalized_claims"] = claims
    if content_directions and not claims:
        assessment_dump["claims_source"] = "none_content_directions_only"

    try:
        from app.core.config import settings

        timeout = settings.external_research_timeout_sec
        search_lim = settings.external_research_web_search_limit
        fetch_lim = settings.external_research_web_fetch_limit
        model_lim = settings.external_research_model_call_limit
    except Exception:
        timeout, search_lim, fetch_lim, model_lim = 60.0, 4, 3, 8

    try:
        block = run_external_research(
            topic=topic,
            angle=angle,
            task_goal=task_goal,
            material_claims=material_claims,
            comment_leads=comment_leads,
            precomputed_claims=claims or None,
            content_directions=content_directions or None,
            skip_trigger_gate=True,
            decision_source="research_need_assessment",
            assessment_decision=decision,
            llm=llm,
            timeout_sec=timeout,
            web_search_limit=search_lim,
            web_fetch_limit=fetch_lim,
            model_call_limit=model_lim,
        )
    except Exception as e:
        return {
            "external_research_status": STATUS_FAILED,
            "external_research_assessment": assessment_dump,
            "external_fact_block": session.get("external_fact_block"),
            "external_research_updated_at": _utc_now(),
            "external_research_context_fingerprint": fp,
            "external_research_idempotent_hit": False,
            "external_research_error": f"{type(e).__name__}",
        }

    active_claims = [c.get("claim", "") for c in claims]
    # 块戳 vs 当前 fp；禁止用 session_fp（SKIP 等路径会更新 session_fp 但保留旧块）
    prev_block_fp = _block_context_fingerprint(existing)
    same_context = bool(prev_block_fp) and (prev_block_fp == fp)
    merged = _merge_fact_blocks(
        previous=existing,
        fresh=block,
        active_claims=active_claims,
        same_context=same_context,
        context_fingerprint=fp,
    )
    status = _map_block_status_to_session(merged)

    return {
        "external_research_status": status,
        "external_research_assessment": assessment_dump,
        "external_fact_block": merged.model_dump(mode="json"),
        "external_research_updated_at": _utc_now(),
        "external_research_context_fingerprint": fp,
        "external_research_idempotent_hit": False,
    }


__all__ = [
    "STATUS_ASSESSED_ONLY",
    "STATUS_ASSESSMENT_FAILED",
    "STATUS_ASSESSING",
    "STATUS_BUDGET_EXHAUSTED",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_IDLE",
    "STATUS_PARTIAL",
    "STATUS_SKIPPED",
    "assess_and_run_for_session",
    "build_discussion_external_facts_block",
    "compute_research_context_fingerprint",
    "external_research_enabled",
]
