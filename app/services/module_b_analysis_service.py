"""账号表现分析服务：固定骨架，可跳过步骤；不扩展 run_agent_pipeline。"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables.config import ensure_config, set_config_context
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.core.config import settings
from app.models.module_b_crosswork_contract import (
    CrossWorkEvidenceItem,
    CrossWorkObservationItem,
)
from app.models.module_b_analysis import (
    CORE_STEPS,
    OPTIONAL_STEPS,
    AccountSynthesis,
    ContentDirection,
    CrossWorkObservation,
    EvidenceRef,
    ExperienceCandidate,
    LayeredClaim,
    ModuleBAnalysisRun,
    ModuleBAnalyzeRequest,
    ReaderNeed,
    SingleNoteCommentAnalysis,
    compute_run_status,
)
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnWorkRecord,
)
from app.services.comment.comment_analyzer import analyze_comments
from app.services.module_b_analysis_store import new_analysis_id, save_analysis
from app.services.module_b_corpus_gate import (
    evaluate_corpus_gate,
    strip_synthetic_from_evidence_metrics,
)
from app.services.module_b_account_synthesis import (
    split_needs_by_repetition,
    synthesize_content_directions,
    synthesize_reader_needs,
    synthesize_reader_needs_layered,
)
from app.services.module_b_single_semantic import (
    analyze_comment_signals,
    analyze_content_structure,
)
from app.services.module_b_evidence import (
    filter_valid_note_ids,
    verify_claim_coverage,
    verify_evidence_list,
    verify_raw_evidence,
)
from app.services.module_b_claims_coverage import (
    classify_claims_coverage,
    coverage_note_line,
    coverage_summary,
)
from app.services.module_b_single_cache import (
    compute_analysis_version,
    compute_work_uid,
    lookup_cached,
    prune_cache,
    store_cached,
)
from app.services.own_account_csv_import import refresh_dataset_capability
from app.services.own_account_opencli import utc_now_iso
from app.services.own_account_store import load_dataset, save_dataset
from app.services.research.material_limits import (
    MATERIAL_BODY_MAX_CHARS,
    MATERIAL_COMMENTS_SHOWN_MAX,
)

KNOWN = [
    "分析结果不写入 CreatorMemory / CreatorReferenceProfile。",
    "经验候选仅为 pending_review，需用户审核。",
    "SYNTHETIC 指标不得进入候选支持证据（结构隔离）。",
    "追问仅允许使用本分析已有证据，不自动二次爬取。",
    "表现对照仅当 Dataset 存在 creator_backend 且 present 的有效指标时可用。",
]

# STAGE12：跨作品 LLM 原始响应留存上限（超出则截断并显式标记）
_CROSS_WORK_RAW_LIMIT = 100_000

#: 单篇评论采集上限，须与 `HybridCommentFetcher.limit_per_note`（默认 100）一致。
#: 仅用于生成诚实的截断提示，不参与采集。
_COMMENT_COLLECT_PER_NOTE = 100


class _CrossWorkLLMOut(BaseModel):
    """跨作品 LLM 输出契约（STAGE12 P0）。

    `observations` 由 `List[Dict[str, Any]]` 改为强类型子模型列表：
    - `format_instructions` 明确列出每条观察的字段名（修复前只声明 `"type": "object"`）
    - `extra="forbid"` 让未定义字段直接解析失败，**不再静默丢失观察**

    后处理从 `row.get(...)`（Dict）改为 `row.<field>`（Model），
    读取的字段名与语义完全不变。
    """

    observations: List[CrossWorkObservationItem] = Field(default_factory=list)
    insufficient_reason: str = ""


class _CandidateLLMOut(BaseModel):
    candidates: List[Dict[str, Any]] = Field(default_factory=list)


def _evidence_to_dict(item: Any) -> Dict[str, Any]:
    """把强类型证据项转成 `verify_evidence_list` 认识的 dict。

    `verify_raw_evidence` 读取 note_id / kind / comment_id / excerpt，
    与 `CrossWorkEvidenceItem` 的字段名完全一致，因此这里只做形态转换，
    **不改变任何证据核验规则**。

    STAGE18C B 方案：同时透传 `evidence_id`（模型生成的证据标识），
    使 claims 能引用到具体证据；`verify_raw_evidence` 不读该字段，
    核验规则本身不受影响。
    """
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        return item.model_dump()
    return {
        "note_id": getattr(item, "note_id", "") or "",
        "kind": getattr(item, "kind", "") or "",
        "comment_id": getattr(item, "comment_id", None),
        "excerpt": getattr(item, "excerpt", "") or "",
        "evidence_id": getattr(item, "evidence_id", None),
    }


def _llm(*, temperature: float = 0.2) -> ChatOpenAI:
    kwargs = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _evidence_from_comments(work: OwnWorkRecord, *, limit: int = 8) -> List[EvidenceRef]:
    refs: List[EvidenceRef] = []
    for c in (work.comments or [])[:limit]:
        if not c.attribution_ok or not (c.text or "").strip():
            continue
        refs.append(
            EvidenceRef(
                note_id=work.note_id,
                kind="comment",
                comment_id=c.comment_id,
                excerpt=(c.text or "")[:180],
                source="opencli_comments",
                verified=True,
            )
        )
    return refs


def _body_evidence(work: OwnWorkRecord) -> Optional[EvidenceRef]:
    text = (work.content or "").strip()
    if work.body_status != "success" or len(text) < 8:
        return None
    return EvidenceRef(
        note_id=work.note_id,
        kind="body",
        excerpt=text[:220],
        source="opencli_note",
        verified=True,
    )


def _assert_no_synthetic_in_refs(refs: Sequence[EvidenceRef]) -> None:
    for r in refs:
        if "SYNTHETIC" in (r.source or "").upper():
            raise ValueError("SYNTHETIC evidence leaked into candidate/claim refs")


def _selectable_works(
    ds: AccountPerformanceDataset, *, max_notes: int
) -> List[OwnWorkRecord]:
    rows = [
        w
        for w in (ds.works or [])
        if w.body_status == "success" or (w.comments_status == "success" and w.comments)
    ]
    return rows[: max(1, int(max_notes))]


def _analyze_one_note(
    work: OwnWorkRecord, *, max_comments_for_llm: int
) -> SingleNoteCommentAnalysis:
    attributed = [
        c for c in (work.comments or []) if c.attribution_ok and (c.text or "").strip()
    ]
    fetched = int(work.comments_count_fetched or len(attributed))
    if work.comments_status != "success" or not attributed:
        return SingleNoteCommentAnalysis(
            note_id=work.note_id,
            title=work.title,
            status="skipped",
            skip_reason=work.comments_error or "无可用已归属评论",
            comments_used=0,
            comments_fetched=fetched,
        )

    # 截断提示：请求上限 vs 实际取得
    # ⚠️ 阈值须与 `HybridCommentFetcher.limit_per_note`（默认 100）保持一致。
    #    此前写 80，与真实采集上限不符，会误导读者以为上限是 80。
    truncated = ""
    if fetched >= _COMMENT_COLLECT_PER_NOTE:
        truncated = (
            f"评论可能被单篇采集上限 {_COMMENT_COLLECT_PER_NOTE} 截断，非评论全集。"
        )
    elif work.comments_status == "success":
        truncated = f"本分析使用已归属评论 {min(len(attributed), max_comments_for_llm)} / 取得 {fetched} 条。"

    inputs = [
        {"text": c.text, "likes": c.likes or 0, "comment_id": c.comment_id}
        for c in attributed
    ]
    snap = analyze_comments(
        inputs,
        note_title=work.title or "",
        max_comments=max_comments_for_llm,
    )
    # 代表性样本 ≠ 结论支持证据（来源真实不代表语义支持该 claim）
    sample_comments = _evidence_from_comments(work, limit=10)
    claims: List[LayeredClaim] = []
    claim_boundary = (
        "本结论来自评论区整体印象；未做「结论↔单条评论」语义对齐。"
        "下方 sample_comments 仅为代表性样本，不是本条 claim 的支持证据。"
    )
    if snap.consensus and "无有效信息" not in snap.consensus:
        claims.append(
            LayeredClaim(
                kind="observation",
                text=snap.consensus,
                note_ids=[work.note_id],
                evidence=[],  # 不自动绑定前几条评论
                sample_limits=truncated,
                conclusion_boundary=claim_boundary,
            )
        )
    if snap.controversy and "无有效信息" not in snap.controversy:
        claims.append(
            LayeredClaim(
                kind="observation",
                text=snap.controversy,
                note_ids=[work.note_id],
                evidence=[],
                sample_limits=truncated,
                conclusion_boundary=claim_boundary,
            )
        )

    dislikes = snap.audience_dislikes or ""
    if "无有效信息" in dislikes:
        dislikes = ""
    viewpoints = [v for v in (snap.core_viewpoints or []) if v and "无有效信息" not in v]

    return SingleNoteCommentAnalysis(
        note_id=work.note_id,
        title=work.title,
        status="success",
        comments_used=min(len(attributed), max_comments_for_llm),
        comments_fetched=fetched,
        truncated_hint=truncated,
        discussion_topic=snap.discussion_topic or "",
        agreement=snap.consensus or "",
        disagreement=snap.controversy or "",
        audience_dislikes=dislikes,
        questions="",  # comment_analyzer 无独立「提问」维度，不冒充
        misunderstandings="",
        form_feedback="",  # 未单独分析表达形式，保持未分析
        core_viewpoints_text="; ".join(viewpoints)[:500],
        claims=claims,
        raw_snapshot=snap.model_dump(),
        sample_comments=sample_comments,
        evidence=[],  # 避免旧前端把样本误当成 claim 支持证据
    )


def _build_account_synthesis(
    *,
    ds: AccountPerformanceDataset,
    works: List[OwnWorkRecord],
    singles: List[SingleNoteCommentAnalysis],
    directions: List[ContentDirection],
    needs: List[ReaderNeed],
    gate: Any,
    account_role: str,
    direction_needs: Optional[List[ReaderNeed]] = None,
    cross_direction_needs: Optional[List[ReaderNeed]] = None,
) -> AccountSynthesis:
    """组装账号级综合报告（六部分）。

    缺数据的部分留空并标注，不编造。
    """
    from app.services.module_b_metric_comparability import (
        evaluate_metric_comparability,
    )

    repeated, isolated = split_needs_by_repetition(needs)

    # --- 方向分层需求（若调用方未单独传入，则按 level 字段拆分）---
    if direction_needs is None or cross_direction_needs is None:
        dir_level = [n for n in needs if getattr(n, "level", "") == "direction"]
        cross_level = [n for n in needs if getattr(n, "level", "") == "cross_direction"]
        direction_needs = dir_level if direction_needs is None else direction_needs
        cross_direction_needs = (
            cross_level if cross_direction_needs is None else cross_direction_needs
        )

    # --- 1. 数据覆盖情况 ---
    attributed = [
        c
        for w in works
        for c in (w.comments or [])
        if c.attribution_ok and (c.text or "").strip()
    ]
    with_body = [w for w in works if w.body_status == "success" and (w.content or "").strip()]
    structures_ok = [
        s for s in singles if s.content_structure is not None and s.content_structure.structure_valid
    ]
    published = sorted(
        [w.published_at for w in works if w.published_at and "SYNTHETIC" not in w.published_at.upper()]
    )
    coverage = {
        "dataset_id": ds.dataset_id,
        "account_role": account_role,
        "works_analyzed": len(works),
        "works_with_body": len(with_body),
        "works_with_comments": len([w for w in works if w.comments_status == "success"]),
        "comments_attributed": len(attributed),
        "singles_analyzed": len([s for s in singles if s.status == "success"]),
        "content_structures_valid": len(structures_ok),
        "time_range": (
            f"{published[0]} ~ {published[-1]}" if published else "未记录发布时间"
        ),
        "corpus_capability": getattr(gate, "capability", ""),
        "corpus_reason": getattr(gate, "capability_reason", ""),
        "distinct_directions": len(directions),
        "repeated_needs": len(repeated),
        "isolated_signals": len(isolated),
        "direction_needs": len(direction_needs),
        "cross_direction_needs": len(cross_direction_needs),
    }

    # --- 3. 读者认可与共鸣 ---
    resonance = [n for n in needs if n.signal_type == "agreement"]
    # --- 5. 争议与反例 ---
    disputes = [
        n
        for n in needs
        if n.signal_type in ("objection", "correction") or n.has_counter_evidence
    ]

    # --- 6. 表现数据与分析局限 ---
    comparability = evaluate_metric_comparability(ds)
    perf_state = comparability.state
    if perf_state == "comparable":
        perf_note = comparability.reason
    elif perf_state == "blocked_by_synthetic":
        perf_note = (
            "本次数据的后台表现为模拟指标，不产出真实绩效结论或排名；"
            "以下内容与读者反馈结论不受影响。"
        )
    elif perf_state == "insufficient":
        perf_note = comparability.reason
    else:
        perf_note = (
            "本 Dataset 无后台导出指标，无法做作品级表现对照；"
            "内容结构与读者反馈结论不受影响。"
        )

    # --- 限制说明 ---
    limitations: List[str] = []
    if len(works) < 3:
        limitations.append(f"作品数仅 {len(works)} 篇，样本不足以代表账号长期规律。")
    if coverage["time_range"] == "未记录发布时间":
        limitations.append("缺少发布时间信息，无法判断时间跨度。")
    if gate is not None and getattr(gate, "capability", "") != "ready":
        limitations.append(getattr(gate, "capability_reason", "") or "语料样本偏薄。")
    truncated = [s for s in singles if "截断" in (s.truncated_hint or "")]
    if truncated:
        limitations.append(
            f"{len(truncated)} 篇作品的评论可能已被采集上限截断，不代表评论全集。"
        )
    if account_role == "demo_account":
        limitations.append(
            "演示账号：内容为公开抓取的他人账号作品与评论，结论仅用于验证分析流程，"
            "不得当作用户本人账号的运营经验。"
        )
    if account_role == "simulated":
        limitations.append(SIMULATED_ROLE_LIMIT)
    if isolated:
        limitations.append(
            f"{len(isolated)} 条信号仅出现在单篇作品，属于孤立观察，"
            "不构成账号普遍需求。"
        )

    # --- 方向分层说明（诚实标注）---
    direction_layer_note = ""
    if directions:
        direction_layer_note = (
            f"内容方向 {len(directions)} 个；"
            f"方向级需求 {len(direction_needs)} 条"
            f"（只属于某一个方向，不代表账号整体）；"
            f"跨方向共同需求 {len(cross_direction_needs)} 条"
            "（证据跨 ≥2 个方向，属账号层面共性）。"
        )
        if not cross_direction_needs:
            limitations.append(
                "未归纳出跨方向共同需求：现有证据不支持账号层面的共性结论，"
                "方向级需求只在其所属方向内成立。"
            )
    else:
        direction_layer_note = (
            "未归纳出内容方向，读者需求无方向归属（level=unassigned），"
            "不可当作账号整体结论使用。"
        )
        limitations.append(
            "未能划分内容方向，本次读者需求未做方向分层，"
            "无法区分方向级需求与账号共性需求。"
        )
    limitations.append(
        "垂直领域（账号所属创作领域）未声明：本次不做垂直领域判断，"
        "内容方向划分只依据作品正文，不代表已确认账号属于同一垂直领域。"
    )

    # --- 摘要 ---
    summary_bits: List[str] = []
    if directions:
        summary_bits.append(
            "识别出 " + str(len(directions)) + " 个内容方向："
            + "、".join(d.name for d in directions[:4])
        )
    if repeated:
        summary_bits.append(
            f"跨作品重复出现的读者需求 {len(repeated)} 条"
        )
    if direction_needs:
        summary_bits.append(
            f"方向级需求 {len(direction_needs)} 条（分属 "
            + "、".join(sorted({n for x in direction_needs for n in x.direction_names})[:3])
            + "）"
        )
    if cross_direction_needs:
        summary_bits.append(
            f"跨方向共同需求 {len(cross_direction_needs)} 条"
        )
    if isolated:
        summary_bits.append(f"孤立信号 {len(isolated)} 条（仅单篇作品）")
    if not summary_bits:
        summary_bits.append("当前数据不足以形成账号级结论")

    return AccountSynthesis(
        coverage=coverage,
        content_directions=directions,
        resonance=resonance,
        repeated_needs=repeated,
        direction_needs=direction_needs,
        cross_direction_needs=cross_direction_needs,
        disputes=disputes,
        performance_note=perf_note,
        performance_state=perf_state,
        limitations=limitations,
        summary="；".join(summary_bits),
        generated_at=utc_now_iso(),
        direction_layer_note=direction_layer_note,
        vertical_domain="unknown",
        vertical_domain_state="unknown",
    )


def _attach_single_semantics(
    result: SingleNoteCommentAnalysis, work: OwnWorkRecord
) -> None:
    """给单篇结果补上内容结构与评论信号（切片二）。

    两条链路独立：正文缺失就只做信号，评论缺失就只做结构，
    任一失败都不影响另一条，也不影响单篇评论分析本身。
    """
    try:
        structure, _rejects = analyze_content_structure(work)
        if structure is not None:
            result.content_structure = structure
    except Exception as e:
        result.semantic_notes = (result.semantic_notes or "") + f"内容结构分析失败：{e}"
    try:
        signals, _rejects2 = analyze_comment_signals(work)
        if signals:
            result.comment_signals = signals
    except Exception as e:
        result.semantic_notes = (result.semantic_notes or "") + f"评论信号分类失败：{e}"


def _materials_block(
    works: List[OwnWorkRecord], singles: List[SingleNoteCommentAnalysis]
) -> str:
    by_id = {s.note_id: s for s in singles}
    parts: List[str] = []
    for w in works:
        s = by_id.get(w.note_id)
        comments = []
        for c in (w.comments or []):
            if not c.attribution_ok or not c.text:
                continue
            cid = c.comment_id or ""
            comments.append(f"comment_id={cid} | {(c.text or '')[:120]}")
            if len(comments) >= MATERIAL_COMMENTS_SHOWN_MAX:
                break
        parts.append(
            f"### note_id={w.note_id}\n"
            f"title={w.title or ''}\n"
            f"body={(w.content or '')[:MATERIAL_BODY_MAX_CHARS]}\n"
            f"single_topic={(s.discussion_topic if s else '')}\n"
            f"agreement={(s.agreement if s else '')}\n"
            f"disagreement={(s.disagreement if s else '')}\n"
            f"comments:\n- " + "\n- ".join(comments)
        )
    return "\n\n".join(parts)


def _run_cross_work_llm(
    works: List[OwnWorkRecord], singles: List[SingleNoteCommentAnalysis]
) -> List[CrossWorkObservation]:
    results, _obs = _run_cross_work_llm_with_observation(works, singles)
    return results


def _run_cross_work_llm_with_observation(
    works: List[OwnWorkRecord], singles: List[SingleNoteCommentAnalysis]
) -> Tuple[List[CrossWorkObservation], Dict[str, Any]]:
    """跨作品 LLM 综合，附带**只记录不影响判定**的观测数据。

    STAGE12 说明：
    - 原实现为 `chain = prompt | llm | parser; chain.invoke(...)`，
      解析后原始响应即丢失，失败无法区分「LLM 判断如此」与「解析/校验问题」。
    - 此处改为**语义等价的手动三步**，在 Pydantic 解析前取得 `AIMessage`：
        config = ensure_config(None)
        with set_config_context(config):
            pv  = prompt.invoke(inputs, config)   # step0
            msg = llm.invoke(pv, config)            # step1 → 原始响应在此
            out = parser.invoke(msg, config)        # step2（保留 run_type="parser" 回调）
      与 `RunnableSequence.invoke` 的逐步执行 + 异常原样 raise 语义一致。
    - **不改变**：Prompt / temperature / 调用参数 / results 构造 / 兜底分支 /
      unverifiable 判定 / 证据校验 / 异常传播（捕获后原样 re-raise）。
    """
    allowed = {w.note_id for w in works}
    parser = PydanticOutputParser(pydantic_object=_CrossWorkLLMOut)
    prompt = ChatPromptTemplate.from_template(
        Path("app/prompts/module_b_cross_work_prompt.txt").read_text(encoding="utf-8")
    )
    llm = _llm(temperature=0.2)
    inputs = {
        "materials_block": _materials_block(works, singles),
        "format_instructions": parser.get_format_instructions(),
    }

    # ── STAGE12 观测：调用前快照 ───────────────────────────────────
    obs: Dict[str, Any] = {
        "raw_response": None,
        "raw_response_chars": 0,
        "response_truncated": False,
        "response_truncated_at": None,
        "parsed_observation_count": None,
        "insufficient_reason": None,
        "parse_error": None,
        "input_material_sha256": hashlib.sha256(
            str(inputs["materials_block"]).encode("utf-8")
        ).hexdigest(),
        "fallback_branch_hit": False,
        "raw_observation_count": 0,
        "valid_observation_count": 0,
        "supporting_evidence_count": 0,
        "counter_evidence_count": 0,
        "reject_count": 0,
        # STAGE18C B 方案：结构覆盖观测计数
        "claims_coverage_passed_count": 0,
        "claims_coverage_failed_count": 0,
        "claims_coverage_note_count": 0,
    }
    call_meta: Dict[str, Any] = {
        "model_name": getattr(llm, "model_name", None) or "unavailable",
        "base_url": getattr(llm, "openai_api_base", None) or "unavailable",
        "temperature": getattr(llm, "temperature", None),
        "max_tokens": (llm.model_kwargs or {}).get("max_tokens") or "unset",
        "top_p": (llm.model_kwargs or {}).get("top_p") or "unset",
        "duration_ms": None,
        "token_usage": "unavailable",
        "streaming": getattr(llm, "streaming", None),
    }

    config = ensure_config(None)
    _t0 = time.perf_counter()
    raw_text: Optional[str] = None
    msg = None
    out: Optional[_CrossWorkLLMOut] = None
    parse_error: Optional[str] = None
    try:
        with set_config_context(config):
            pv = prompt.invoke(inputs, config)  # step0
            msg = llm.invoke(pv, config)  # step1 → AIMessage（原始响应在此）
            raw_text = getattr(msg, "content", None)
            if isinstance(raw_text, list):  # 多模态内容块
                raw_text = "".join(
                    str(b.get("text", "")) if isinstance(b, dict) else str(b)
                    for b in raw_text
                )
            raw_text = raw_text or ""
            obs["raw_response_chars"] = len(raw_text)
            if len(raw_text) > _CROSS_WORK_RAW_LIMIT:
                obs["response_truncated"] = True
                obs["response_truncated_at"] = _CROSS_WORK_RAW_LIMIT
                raw_text = raw_text[:_CROSS_WORK_RAW_LIMIT]
            obs["raw_response"] = raw_text

            # usage（服务端不可得时保持 "unavailable"，不猜测）
            try:
                usage = getattr(msg, "usage_metadata", None) or (
                    (getattr(msg, "response_metadata", None) or {}).get("usage")
                )
                if isinstance(usage, dict) and usage:
                    call_meta["token_usage"] = usage
                elif isinstance(usage, dict):
                    call_meta["token_usage"] = "unavailable"
            except Exception:  # pragma: no cover - 仅观测，绝不影响主流程
                call_meta["token_usage"] = "unavailable"

            # step2：与原 parser.invoke 等价；异常捕获后原样抛出
            try:
                out = parser.invoke(msg, config)
            except Exception as e:
                parse_error = "%s: %s" % (type(e).__name__, str(e))
                obs["parse_error"] = parse_error
                raise
    finally:
        call_meta["duration_ms"] = int((time.perf_counter() - _t0) * 1000)

    assert out is not None  # 未走到这里说明已抛异常
    obs["parsed_observation_count"] = len(out.observations or [])
    obs["raw_observation_count"] = obs["parsed_observation_count"]
    obs["insufficient_reason"] = out.insufficient_reason or ""
    obs["call_meta"] = call_meta

    results: List[CrossWorkObservation] = []
    reject_total = 0
    for row in out.observations or []:
        # ── STAGE12 P0：row 现在是强类型 CrossWorkObservationItem ──
        # 字段语义与改造前的 row.get(...) 读取完全一致，只是来源从
        # 「可能缺字段的 Dict」变成「Schema 保证存在的 Model」。
        # 旧别名（supporting_excerpts / counter_excerpts / text / sample_limits）
        # 已由 extra="forbid" 从契约层面排除，无需再回退读取。
        raw_ids = [str(x) for x in (row.note_ids or []) if str(x).strip()]
        note_ids, bad_ids = filter_valid_note_ids(raw_ids, allowed)
        reject_notes: List[str] = []
        if bad_ids:
            reject_notes.append("invalid_note_ids:" + ",".join(bad_ids))
        if len(note_ids) < 2:
            # 关键 noteId 无效后不足 2 篇 → 拒收该观察（不替换成别的作品）
            continue

        raw_supports = [_evidence_to_dict(e) for e in (row.supporting_evidence or [])]
        raw_counters = [_evidence_to_dict(e) for e in (row.counter_evidence or [])]
        supports, support_rejects = verify_evidence_list(
            raw_supports, works=works, allowed_note_ids=allowed
        )
        counters, counter_rejects = verify_evidence_list(
            raw_counters, works=works, allowed_note_ids=allowed
        )
        reject_notes.extend(support_rejects)
        reject_notes.extend(counter_rejects)

        # 证据 note 必须落在声明的 note_ids 内
        # STAGE18C B 方案：过滤掉的证据其 evidence_id 会从集合中消失，
        # 但 claims 仍可能引用它 —— 这正是**期望的缺口信号**。
        # 因此这里**不得**重新编号、**不得**静默删除引用；
        # 失效引用由下面的 verify_claim_coverage 记入 claims_coverage_notes。
        supports = [e for e in supports if e.note_id in note_ids]
        counters = [e for e in counters if e.note_id in note_ids]

        text = str(row.observation or "").strip()
        if not text:
            continue
        kind = str(row.kind or "observation")
        if kind not in ("fact", "observation", "hypothesis"):
            kind = "observation"

        # 无任何可核验支持证据 → 不可验证观察（可保留说明，但不进候选）
        unverifiable = len(supports) == 0
        if unverifiable and kind == "fact":
            continue  # 事实必须可核验

        # STAGE18C B 方案：结构覆盖校验（claims ↔ evidence 引用）
        # 注意：这是**结构**检查，不是语义蕴含判断。
        # 校验失败**不丢弃观察**，只把可追踪原因写入 claims_coverage_notes。
        claims = list(getattr(row, "claims", None) or [])
        coverage_passed, coverage_notes = verify_claim_coverage(
            claims,
            supporting_evidence=supports,
            counter_evidence=counters,
        )
        if coverage_notes:
            reject_notes.extend(coverage_notes)

        reject_total += len(reject_notes)
        results.append(
            CrossWorkObservation(
                observation=text,
                note_ids=note_ids,
                supporting_evidence=supports,
                counter_evidence=counters,
                sample_and_fetch_limits=str(
                    row.sample_and_fetch_limits
                    or "基于本 Dataset 已采集评论，可能被上限截断。"
                ),
                conclusion_boundary=str(
                    row.conclusion_boundary
                    or "外部测试语料上的有限观察，不能当作自有账号已验证规律。"
                ),
                kind=kind,  # type: ignore[arg-type]
                evidence_reject_notes=reject_notes[:20],
                unverifiable=unverifiable,
                claims=claims,
                claims_coverage_passed=coverage_passed,
                claims_coverage_notes=coverage_notes,
            )
        )
    if not results and (out.insufficient_reason or "").strip():
        obs["fallback_branch_hit"] = True
        results.append(
            CrossWorkObservation(
                observation="证据不足以形成可靠跨作品规律："
                + out.insufficient_reason.strip(),
                note_ids=[w.note_id for w in works[:3]],
                sample_and_fetch_limits="门禁后样本仍不足或主题不可比。",
                conclusion_boundary="停止过强结论。",
                kind="observation",
                unverifiable=True,
            )
        )
    obs["valid_observation_count"] = len(
        [r for r in results if not (r.unverifiable and r.observation.startswith("证据不足以形成可靠跨作品规律"))]
    )
    obs["supporting_evidence_count"] = sum(
        len(r.supporting_evidence or []) for r in results
    )
    obs["counter_evidence_count"] = sum(len(r.counter_evidence or []) for r in results)
    obs["reject_count"] = reject_total
    # STAGE18C B 方案：结构覆盖观测计数（通过 / 失败 / 原因条数）
    obs["claims_coverage_passed_count"] = sum(
        1 for r in results if r.claims_coverage_passed
    )
    obs["claims_coverage_failed_count"] = sum(
        1 for r in results if not r.claims_coverage_passed
    )
    obs["claims_coverage_note_count"] = sum(
        len(r.claims_coverage_notes or []) for r in results
    )
    return results, obs


def _confidence_for_candidate(
    *,
    note_ids: Sequence[str],
    supports: Sequence[EvidenceRef],
    counters: Sequence[EvidenceRef],
    sample_limits: str,
) -> tuple[str, str]:
    """诚实置信：不以「3 篇 + 3 摘录 + 无反例」自动升 medium。"""
    support_notes = {e.note_id for e in supports if e.verified}
    truncated = "截断" in (sample_limits or "")
    if counters:
        return (
            "low",
            f"存在 {len(counters)} 条已核验反例；仅作有限观察，未充分验证。",
        )
    if len(note_ids) < 3 or len(support_notes) < 2:
        return (
            "low",
            f"仅 {len(note_ids)} 篇作品、{len(support_notes)} 篇有已核验支持证据；"
            "两篇及以下不得包装为普遍创作规律。",
        )
    if truncated:
        return (
            "low",
            "评论可能被采集上限截断；证据覆盖有限，置信保持 low。",
        )
    if len(supports) < 2:
        return "low", "已核验支持证据不足 2 条。"
    # 即使多篇多证据，无独立复核前最多 low→说明有限；不自动 medium
    return (
        "low",
        f"已核验支持证据 {len(supports)} 条、覆盖 {len(support_notes)} 篇；"
        "未经更多样本复核，不作 medium/high。",
    )


def _candidates_from_cross(
    cross: List[CrossWorkObservation],
    works: List[OwnWorkRecord],
) -> List[ExperienceCandidate]:
    """候选只使用观察上已核验的支持/反例；禁止用无关正文评论补齐。"""
    allowed = {w.note_id for w in works}
    out: List[ExperienceCandidate] = []
    for obs in cross:
        if obs.unverifiable:
            continue
        if obs.kind == "hypothesis" and not obs.supporting_evidence:
            continue
        if "证据不足" in (obs.observation or "") or "无法形成可靠" in (
            obs.observation or ""
        ):
            continue

        # 再次核验（防未走 LLM 路径的脏数据）；不补齐无关材料
        supports, _ = verify_evidence_list(
            obs.supporting_evidence, works=works, allowed_note_ids=allowed
        )
        counters, _ = verify_evidence_list(
            obs.counter_evidence, works=works, allowed_note_ids=allowed
        )
        supports = [
            e
            for e in supports
            if e.verified
            and e.note_id in obs.note_ids
            and "SYNTHETIC" not in (e.source or "").upper()
        ]
        counters = [
            e
            for e in counters
            if e.verified
            and e.note_id in obs.note_ids
            and "SYNTHETIC" not in (e.source or "").upper()
        ]

        if not supports:
            continue  # 无有效支持证据 → 拒绝生成候选

        try:
            _assert_no_synthetic_in_refs(supports)
            _assert_no_synthetic_in_refs(counters)
        except ValueError:
            continue

        conf, conf_reason = _confidence_for_candidate(
            note_ids=obs.note_ids,
            supports=supports,
            counters=counters,
            sample_limits=obs.sample_and_fetch_limits,
        )

        # scope 只描述**经验的适用范围**，不承担「是否可成为正式记忆」的含义。
        # 「能否成为记忆」由 CreatorMemory 的来源核验 / 身份追溯 / 人工审核决定，
        # 不写在适用范围里。
        # 适用范围取本次分析自身的边界与样本限制（通用措辞），
        # 不写死题材（原实现硬编码「读书分享图文讨论」，与语料无关且不可泛化）。
        _scope = "；".join(
            x
            for x in (
                (obs.conclusion_boundary or "").strip(),
                (obs.sample_and_fetch_limits or "").strip(),
            )
            if x
        )
        if not _scope:
            _scope = "仅适用于与本次分析语料相近的作品与讨论场景。"

        out.append(
            ExperienceCandidate(
                candidate_id="cand_" + uuid.uuid4().hex[:10],
                conclusion=obs.observation,
                scope=_scope,
                supporting_evidence=supports[:6],
                counter_evidence=counters[:4],  # 保留真实反例，不删
                confidence=conf,  # type: ignore[arg-type]
                confidence_reason=conf_reason,
                data_limits=obs.sample_and_fetch_limits,
                next_verification="在更多同主题作品上复核该观察是否重复出现，并检查反例。",
            )
        )
        if len(out) >= 5:
            break
    return out


def run_analysis(
    req: ModuleBAnalyzeRequest, *, analysis_id: Optional[str] = None
) -> ModuleBAnalysisRun:
    """同步执行固定骨架：数据检查 → 单篇评论 → 跨作品 → 候选。

    阶段 2 底座增强：
    - 单篇结果按内容指纹 + 分析版本复用（命中则零 LLM 调用）；
    - 分步真实状态写入 `step_status`；
    - 整体状态按「核心步骤 / 可选步骤」规则推导，不再用一个 partial 混装。
    """
    ds = load_dataset(req.dataset_id)
    if ds is None:
        raise FileNotFoundError(f"dataset not found: {req.dataset_id}")

    now = utc_now_iso()
    refresh_dataset_capability(ds)
    cap_notes = list(ds.analysis_capability_notes or [])
    run = ModuleBAnalysisRun(
        analysis_id=analysis_id or new_analysis_id(),
        dataset_id=ds.dataset_id,
        account_role=ds.account_role,
        display_label=ds.display_label or _default_label(ds.account_role),
        status="running",
        created_at=now,
        updated_at=now,
        known_limits=list(KNOWN) + list(ds.known_limits or []),
        performance_comparison_available=bool(ds.performance_comparison_available),
        analysis_capability_notes=cap_notes,
        core_steps=list(CORE_STEPS),
        optional_steps=list(OPTIONAL_STEPS),
    )
    if ds.account_role == "demo_account":
        run.known_limits.append(
            "演示账号：内容为公开抓取的他人账号作品/评论；后台表现为模拟数据。"
            "结论仅用于验证分析流程，不得当作真实账号运营经验。"
        )
    if ds.account_role == "simulated":
        run.known_limits.append(SIMULATED_ROLE_LIMIT)
    if not run.performance_comparison_available:
        run.known_limits.append(
            "表现对照不可用：无 creator_backend 有效指标（synthetic 不计入）。"
        )
    save_analysis(run)

    # Step 1: 数据检查 / 门禁
    gate = ds.corpus_gate or evaluate_corpus_gate(ds)
    run.corpus_gate = gate.model_dump(mode="json")
    run.steps_executed.append("data_check")
    works = _selectable_works(ds, max_notes=req.max_notes_to_analyze)

    if not works:
        run.status = "blocked"
        run.error = "无可分析作品（正文与评论皆不可用）"
        run.step_status["data_check"] = "blocked"
        run.step_status["single_note_comments"] = "not_attempted"
        run.step_status["content_structure"] = "not_attempted"
        run.step_status["reader_needs"] = "not_attempted"
        run.step_status["cross_work"] = "not_attempted"
        run.step_status["experience_candidates"] = "not_attempted"
        run.step_status["claims_coverage"] = "not_attempted"
        run.updated_at = utc_now_iso()
        return save_analysis(run)

    run.step_status["data_check"] = "completed"

    # Step 2: 单篇评论分析（含复用机制）
    singles: List[SingleNoteCommentAnalysis] = []
    analysis_version = compute_analysis_version()
    reused = 0
    analyzed = 0
    cache_changed = False
    for idx, w in enumerate(works):
        work_uid = compute_work_uid(w, index=idx)
        # 结构隔离：分析输入不传 SYNTHETIC metrics
        _ = strip_synthetic_from_evidence_metrics(w.metrics)
        cached = lookup_cached(
            ds, w, work_uid=work_uid, analysis_version=analysis_version
        )
        if cached is not None:
            singles.append(cached)
            reused += 1
            continue
        try:
            result = _analyze_one_note(
                w, max_comments_for_llm=req.max_comments_per_note_for_llm
            )
            analyzed += 1
            # 切片二：单篇语义分析（内容结构 + 评论信号）
            if req.run_single_semantics:
                _attach_single_semantics(result, w)
            if store_cached(
                ds,
                w,
                result,
                work_uid=work_uid,
                analysis_version=analysis_version,
                analyzed_at=utc_now_iso(),
            ):
                cache_changed = True
            singles.append(result)
        except Exception as e:
            singles.append(
                SingleNoteCommentAnalysis(
                    note_id=w.note_id,
                    title=w.title,
                    status="failed",
                    skip_reason=str(e),
                    comments_fetched=w.comments_count_fetched,
                )
            )
        run.single_note = singles
        run.updated_at = utc_now_iso()
        save_analysis(run)
    run.single_note = singles
    run.llm_usage["singles_reused"] = reused
    run.llm_usage["singles_analyzed"] = analyzed
    if reused:
        run.known_limits.append(
            f"复用已有单篇分析 {reused} 篇（内容指纹与分析版本未变，零 LLM 调用）。"
        )
    ok_singles = [s for s in singles if s.status == "success"]
    if ok_singles and len(ok_singles) == len(singles):
        run.step_status["single_note_comments"] = "completed"
    elif ok_singles:
        run.step_status["single_note_comments"] = "partial"
        run.known_limits.append(
            f"{len(singles) - len(ok_singles)} 篇单篇分析失败或跳过。"
        )
    else:
        run.step_status["single_note_comments"] = "failed"
    run.steps_executed.append("single_note_comments")

    # 清理失效缓存并回写 Dataset（供下次运行复用）
    if cache_changed or True:
        try:
            prune_cache(
                ds,
                valid_work_uids=[
                    compute_work_uid(w, index=i) for i, w in enumerate(works)
                ],
            )
            save_dataset(ds)
        except Exception:
            pass

    # Step 3: 账号级综合（切片二）
    user_skipped: List[str] = []
    gate_blocked: List[str] = []
    # 3a. 内容结构跨作品综合
    directions: List[ContentDirection] = []
    dir_diag: List[str] = []
    if not req.run_cross_work or not req.run_single_semantics:
        run.steps_skipped.append("content_structure")
        run.step_status["content_structure"] = "skipped"
        user_skipped.append("content_structure")
    else:
        try:
            directions, dir_diag = synthesize_content_directions(singles, works)
            if directions:
                run.steps_executed.append("content_structure")
                run.step_status["content_structure"] = "completed"
            else:
                run.steps_skipped.append("content_structure")
                run.step_status["content_structure"] = "skipped"
                run.known_limits.append(
                    "内容方向综合未产出可用方向："
                    + ("; ".join(dir_diag) if dir_diag else "证据不足")
                )
        except Exception as e:
            run.steps_skipped.append("content_structure")
            run.step_status["content_structure"] = "failed"
            run.known_limits.append(f"内容方向综合失败：{e}")

    # 3b. 读者需求综合（方向分层：方向级 + 跨方向共同）
    needs: List[ReaderNeed] = []
    direction_needs: List[ReaderNeed] = []
    cross_direction_needs: List[ReaderNeed] = []
    need_diag: List[str] = []
    if not req.run_cross_work or not req.run_single_semantics:
        run.steps_skipped.append("reader_needs")
        run.step_status["reader_needs"] = "skipped"
        user_skipped.append("reader_needs")
    else:
        try:
            (
                direction_needs,
                cross_direction_needs,
                need_diag,
            ) = synthesize_reader_needs_layered(singles, works, directions)
            needs = direction_needs + cross_direction_needs
            if needs:
                run.steps_executed.append("reader_needs")
                run.step_status["reader_needs"] = "completed"
            else:
                run.steps_skipped.append("reader_needs")
                run.step_status["reader_needs"] = "skipped"
                run.known_limits.append(
                    "读者需求综合未产出可用需求："
                    + ("; ".join(need_diag) if need_diag else "证据不足")
                )
        except Exception as e:
            run.steps_skipped.append("reader_needs")
            run.step_status["reader_needs"] = "failed"
            run.known_limits.append(f"读者需求综合失败：{e}")

    # Step 4: 跨作品观察（旧链路，保留兼容）
    cross: List[CrossWorkObservation] = []
    # 甲阶段：claims 覆盖状态在**所有**分支都要有值，避免"缺失即静默"。
    # 默认 not_attempted（该步骤未执行）；实际执行后由下面的 classify 覆盖。
    run.step_status["claims_coverage"] = "not_attempted"
    if not req.run_cross_work:
        run.steps_skipped.append("cross_work")
        run.step_status["cross_work"] = "skipped"
        user_skipped.append("cross_work")
        run.step_status["claims_coverage"] = "not_attempted"
    elif not gate.passed_for_cross_work:
        run.steps_skipped.append("cross_work")
        run.step_status["cross_work"] = "skipped"
        gate_blocked.append("cross_work")
        run.step_status["claims_coverage"] = "not_attempted"
        run.known_limits.append(
            f"语料门禁未通过（{gate.capability}），已跳过跨作品综合："
            + "; ".join(gate.reasons or [])
        )
    else:
        try:
            analyzable = [
                w
                for w in works
                if w.body_status == "success"
                and any(c.attribution_ok and c.text for c in (w.comments or []))
            ]
            if len(analyzable) < 3:
                run.steps_skipped.append("cross_work")
                run.step_status["cross_work"] = "skipped"
                run.step_status["claims_coverage"] = "not_applicable"
                run.known_limits.append("可综合作品不足 3 篇，跳过跨作品。")
            else:
                cross, cross_obs = _run_cross_work_llm_with_observation(
                    analyzable, singles
                )
                run.steps_executed.append("cross_work")
                run.step_status["cross_work"] = "completed"
                # STAGE12 可观测性：仅记录，不参与任何判定
                _call_meta = cross_obs.pop("call_meta", {}) or {}
                run.cross_work_raw = cross_obs
                run.cross_work_call_meta = _call_meta
                # 甲阶段：跨作品层 claims 结构覆盖的可观测性（纯观测）。
                # **不改变** run.step_status["cross_work"] —— 分析完成与结构覆盖完整
                # 是两件正交的事，不能混为一谈。
                _cov_state = classify_claims_coverage(
                    cross, created_at=run.created_at, step_attempted=True
                )
                run.step_status["claims_coverage"] = _cov_state
                _cov_summary = coverage_summary(cross)
                run.cross_work_raw["claims_coverage_summary"] = _cov_summary
                run.known_limits.append(coverage_note_line(_cov_state, _cov_summary))
        except Exception as e:
            run.steps_skipped.append("cross_work")
            run.step_status["cross_work"] = "failed"
            run.step_status["claims_coverage"] = "not_attempted"
            run.known_limits.append(f"跨作品 LLM 失败，已跳过：{e}")
    run.cross_work = cross
    save_analysis(run)

    # Step 5: 生成账号级综合报告
    run.account_synthesis = _build_account_synthesis(
        ds=ds,
        works=works,
        singles=singles,
        directions=directions,
        needs=needs,
        gate=gate,
        account_role=ds.account_role,
        direction_needs=direction_needs,
        cross_direction_needs=cross_direction_needs,
    )

    # Step 6: 经验候选
    cands: List[ExperienceCandidate] = []
    if not req.run_candidates:
        run.steps_skipped.append("experience_candidates")
        run.step_status["experience_candidates"] = "skipped"
        user_skipped.append("experience_candidates")
    elif not cross:
        run.steps_skipped.append("experience_candidates")
        run.step_status["experience_candidates"] = "skipped"
        run.known_limits.append("无跨作品观察，不生成经验候选（避免无证据拼凑）。")
    else:
        cands = _candidates_from_cross(cross, works)
        run.steps_executed.append("experience_candidates")
        run.step_status["experience_candidates"] = "completed"
    run.experience_candidates = cands

    # 整体状态：按核心/可选步骤规则推导
    run.status = compute_run_status(
        run.step_status,
        core_steps=CORE_STEPS,
        optional_steps=OPTIONAL_STEPS,
        user_skipped=user_skipped,
        gate_blocked=gate_blocked,
        has_results=bool(ok_singles),
        error=run.error,
    )
    run.updated_at = utc_now_iso()
    return save_analysis(run)


def _default_label(account_role: str) -> str:
    if account_role == "external_public":
        return "外部测试语料"
    if account_role == "demo_account":
        return "演示账号（大 V 公开语料）"
    if account_role == "simulated":
        return "模拟创作者语料"
    return "自有账号语料"


# 模拟身份的专属限制说明（与 demo_account 措辞分开，互不影响）
SIMULATED_ROLE_LIMIT = (
    "模拟身份：内容派生自公开原型账号的公开作品与评论；"
    "本账号为独立模拟身份，与原型账号不存在拥有权或绑定关系，"
    "结论仅在模拟环境内有效，不代表任何真实账号的经营经验。"
)
