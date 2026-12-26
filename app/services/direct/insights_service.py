"""
Direct 阶段 A：选题处理 = Adapter + 选题对齐机会服务。

材料只来自 DirectTask 绑定 run；候选/确认写回 DirectTask。
不再维护平行 LLM 选题内核；调用 build_content_opportunities。
"""

from __future__ import annotations

import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import NoteItem
from app.services.content_opportunity import (
    ContentOpportunity,
    OpportunityPack,
    build_content_opportunities,
    format_selected_opportunity_block,
    opportunity_to_public_dict,
)
from app.services.direct.task_store import _utc_now, load_task, save_task
from app.services.note_bundle_store import extract_note_id, load_bundle
from app.services.research.run_store import load_result, load_run
from app.services.writing_ammo import _resolve_note_id


class DirectTaskInsightsError(Exception):
    def __init__(self, code: str, message: str, *, task: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.task = task


BuildOppFn = Callable[..., OpportunityPack]

_POST_READY_STAGES = frozenset(
    {
        "results_ready",
        "insights_ready",
        "angle_selection",
        "angle_confirmed",
        "writing",
        "done",
    }
)

_COMMENT_KINDS = frozenset({"comment", "snapshot"})


def _clip(text: str, n: int = 200) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def _public_from_rec(rec: Dict[str, Any]) -> Dict[str, Any]:
    from app.services.direct.task_service import _public_task

    return _public_task(rec)


def load_task_bound_items(task_rec: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
    run_id = (task_rec.get("run_id") or "").strip()
    if not run_id:
        raise DirectTaskInsightsError("run_missing", "任务缺少 run_id，无法整理研究发现")
    run = load_run(run_id)
    if not run:
        raise DirectTaskInsightsError("run_not_found", "绑定的采集任务不存在")
    payload = load_result(run_id)
    if not payload:
        raise DirectTaskInsightsError("result_missing", "结果文件缺失")
    items = payload.get("items") or []
    if not isinstance(items, list) or not items:
        raise DirectTaskInsightsError("empty_result", "没有可用研究材料，无法整理发现或推荐选题")
    return run_id, items, payload


def items_to_note_items(items: Sequence[Dict[str, Any]], *, max_notes: int = 20) -> List[NoteItem]:
    out: List[NoteItem] = []
    for it in list(items)[: max(1, max_notes)]:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip() or "（无标题）"
        content = str(it.get("content") or "")
        try:
            likes = int(it.get("likes") or 0)
        except (TypeError, ValueError):
            likes = 0
        try:
            favorites = int(it.get("favorites") or 0)
        except (TypeError, ValueError):
            favorites = 0
        try:
            comments = int(it.get("comments") or 0)
        except (TypeError, ValueError):
            comments = 0
        tags = it.get("tags") if isinstance(it.get("tags"), list) else []
        out.append(
            NoteItem(
                title=title,
                content=content,
                likes=likes,
                favorites=favorites,
                comments=comments,
                tags=[str(t) for t in tags if str(t).strip()],
                author=(str(it.get("author")).strip() if it.get("author") else None),
                publish_time=(str(it.get("publish_time")).strip() if it.get("publish_time") else None),
                url=(str(it.get("url") or "").strip() or None),
                content_type=(str(it.get("content_type")).strip() if it.get("content_type") else None),
                keyword_used=(str(it.get("keyword_used")).strip() if it.get("keyword_used") else None),
            )
        )
    return out


def count_materials_with_comment_text(notes: Sequence[NoteItem]) -> int:
    """仅统计当前笔记能 load 到的 bundle 是否含评论正文（不读其它任务）。"""
    n = 0
    for note in notes:
        nid = _resolve_note_id(note) or extract_note_id(note.url or "", fallback="")
        if not nid or nid == "unknown":
            continue
        bundle = load_bundle(nid)
        if not bundle:
            continue
        raw = list(bundle.comments_raw or [])
        if any(str(c).strip() for c in raw):
            n += 1
    return n


def _apply_no_comment_audience_guard(
    pack: OpportunityPack,
    *,
    materials_with_comment_text: int,
) -> OpportunityPack:
    """
    Direct 改良（不改选题对齐）：无评论正文时去掉评论/快照类证据，
    并清除易被当成「评论区受众需求」的 audience_need；不足则丢弃候选。
    """
    if materials_with_comment_text > 0:
        return pack

    msg = "本次材料缺少评论正文；未采用评论区受众需求信号，请勿把正文作者观点当作受众共识。"
    if msg not in pack.limitations:
        pack.limitations = [msg] + list(pack.limitations or [])

    kept: List[ContentOpportunity] = []
    dropped = 0
    for o in list(pack.opportunities or []):
        evs = [
            e
            for e in (o.evidence or [])
            if (e.text or "").strip() and (e.kind or "").strip().lower() not in _COMMENT_KINDS
        ]
        if not evs:
            dropped += 1
            continue
        o.evidence = evs
        # 无评论时不展示「受众需求」字段，避免伪评论区信号
        o.audience_need = ""
        lim = (o.limitations or "").strip()
        extra = "无评论正文，未采信评论区受众信号"
        if extra not in lim:
            o.limitations = (lim + "；" + extra).strip("；")[:160]
        kept.append(o)

    pack.opportunities = kept[:3]
    if dropped:
        pack.degraded = list(pack.degraded or []) + [f"direct_dropped_comment_only:{dropped}"]
    return pack


def _note_id_to_index(notes: Sequence[NoteItem]) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for i, note in enumerate(notes, start=1):
        nid = _resolve_note_id(note) or extract_note_id(note.url or "", fallback="")
        if nid and nid != "unknown":
            mapping[nid] = i
        # 也按 url 末段
        if note.url:
            extracted = extract_note_id(note.url, fallback="")
            if extracted and extracted != "unknown":
                mapping[extracted] = i
    return mapping


def _map_evidence(
    evidence: Sequence[Dict[str, Any]],
    *,
    id_to_index: Dict[str, int],
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        text = str(e.get("text") or "").strip()
        if not text:
            continue
        nid = str(e.get("note_id") or "").strip()
        idx = id_to_index.get(nid) if nid else None
        out.append(
            {
                "note_index": int(idx) if idx else 0,
                "note_id": nid,
                "note_title": str(e.get("note_title") or "")[:120],
                "quote": _clip(text, 160),
                "kind": str(e.get("kind") or "body")[:32],
            }
        )
    return out[:6]


def pack_to_direct_payload(
    pack: OpportunityPack,
    *,
    task_id: str,
    run_id: str,
    notes: Sequence[NoteItem],
    materials_with_comment_text: int,
    user_feedback: str = "",
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """OpportunityPack → Direct research_snapshot + angle_candidates（含完整 opportunity 快照）。"""
    id_to_index = _note_id_to_index(notes)
    gaps = [_clip(x, 240) for x in (pack.limitations or []) if str(x).strip()][:8]
    for d in pack.degraded or []:
        if str(d).strip() and str(d) not in gaps:
            gaps.append(_clip(f"降级：{d}", 240))

    facts = [_clip(f, 400) for f in (pack.observed_facts or []) if str(f).strip()][:8]
    findings = [
        {
            "content": f,
            "strength": "single",
            "evidence": [],
            "supports": "",
            "cannot_infer": "",
        }
        for f in facts
    ]

    # 受众信号：仅在有评论正文时，从候选的 audience_need 提炼（且需有 comment/snapshot 证据）
    audience_signals: List[Dict[str, Any]] = []
    if materials_with_comment_text > 0:
        for o in pack.opportunities[:3]:
            need = (o.audience_need or "").strip()
            if not need:
                continue
            has_comment_ev = any(
                (e.kind or "").lower() in _COMMENT_KINDS and (e.text or "").strip()
                for e in (o.evidence or [])
            )
            if not has_comment_ev:
                continue
            audience_signals.append(
                {
                    "content": _clip(need, 400),
                    "strength": "recurring" if o.evidence_strength == "strong" else "single",
                    "evidence": _map_evidence(
                        [asdict_evidence(e) for e in o.evidence],
                        id_to_index=id_to_index,
                    ),
                    "supports": "",
                    "cannot_infer": "单条机会上的受众表述，不能当作全体共识",
                }
            )

    narrative_bits = []
    if facts:
        narrative_bits.append("；".join(facts[:3]))
    if pack.opportunities:
        narrative_bits.append(f"基于当前材料整理出 {len(pack.opportunities)} 个有证据的创作方向。")
    else:
        narrative_bits.append("当前材料不足以形成可靠的创作选题推荐。")
    if materials_with_comment_text == 0:
        narrative_bits.append("缺少评论正文，已避免把作者观点写成评论区受众需求。")

    candidates: List[Dict[str, Any]] = []
    short = (task_id or "dt")[-8:]
    for i, o in enumerate(list(pack.opportunities or [])[:3]):
        pub = opportunity_to_public_dict(o, index=i)
        # 无有效 evidence 的候选不得进入（双保险；build 已过滤）
        ev_raw = [e for e in (pub.get("evidence") or []) if str(e.get("text") or "").strip()]
        if not ev_raw or not (pub.get("title") or "").strip():
            continue
        angle_id = f"opp_{short}_{i}_{uuid.uuid4().hex[:6]}"
        mapped_ev = _map_evidence(ev_raw, id_to_index=id_to_index)
        evidence_note = "；".join(
            f"[{e.get('note_title') or e.get('note_id') or '#'}|{e.get('kind')}] {_clip(e.get('text') or '', 80)}"
            for e in ev_raw[:3]
        )
        candidates.append(
            {
                "angle_id": angle_id,
                "title": _clip(str(pub.get("title") or ""), 80),
                "angle": _clip(str(pub.get("audience_need") or pub.get("novelty") or ""), 200),
                "why": _clip(str(pub.get("novelty") or ""), 280),
                "evidence_note": _clip(evidence_note, 280),
                "caution": _clip(str(pub.get("limitations") or ""), 240),
                # M2：保留字段兼容 Schema；不再按列表位次自动标「较推荐」
                "is_recommended": False,
                "evidence": mapped_ev,
                # 完整机会快照（供确认 / 后续 Writer）
                "opportunity": pub,
            }
        )

    snapshot = {
        "narrative": _clip(" ".join(narrative_bits), 800),
        "findings": findings,
        "audience_signals": audience_signals[:4],
        "gaps": gaps,
        "material_count": len(notes),
        "materials_with_comment_text": int(materials_with_comment_text),
        "source_run_id": run_id,
        "source_task_id": task_id,
        "user_feedback": _clip(user_feedback, 400),
        "engine": "content_opportunity",
        "note_ids_used": list(pack.note_ids_used or []),
        "degraded": list(pack.degraded or []),
        "observed_facts": facts,
    }
    return snapshot, candidates


def asdict_evidence(e: Any) -> Dict[str, Any]:
    return {
        "note_id": getattr(e, "note_id", "") or "",
        "note_title": getattr(e, "note_title", "") or "",
        "kind": getattr(e, "kind", "") or "",
        "text": getattr(e, "text", "") or "",
    }


def _compose_intent_fields(rec: Dict[str, Any]) -> Dict[str, str]:
    brief = rec.get("research_brief") if isinstance(rec.get("research_brief"), dict) else {}
    # M11-0a：把**真正的创作目标（交付承诺）**与**研究请求**一并取出。
    # rec → brief 回退，与 direct/writer_service.py 的既有写法一致。
    # 注意：此处**不做** task_goal 顶替（B2.1）—— 空就是空，交给下游如实呈现。
    return {
        "research_subject": (rec.get("subject") or brief.get("subject") or "").strip(),
        "task_goal": (rec.get("user_goal") or brief.get("task_goal") or "").strip(),
        "content_angle": (rec.get("content_angle") or brief.get("content_angle") or "").strip(),
        "creation_goal": str(
            rec.get("creation_goal") or brief.get("creation_goal") or ""
        ).strip(),
        "research_request": str(
            rec.get("research_request") or brief.get("research_request") or ""
        ).strip(),
    }


def _build_from_task_materials(
    rec: Dict[str, Any],
    *,
    user_feedback: str = "",
    build_fn: Optional[BuildOppFn] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], str]:
    """装载材料并生成 snapshot/candidates；不写盘。失败抛错，供调用方保留旧态。"""
    run_id, raw_items, _payload = load_task_bound_items(rec)
    notes = items_to_note_items(raw_items)
    if not notes:
        raise DirectTaskInsightsError(
            "empty_result",
            "没有可用研究材料，无法整理发现或推荐选题",
            task=_public_from_rec(rec),
        )

    from app.services.creator_experience_utils import coerce_allow_fictional_experience

    with_comments = count_materials_with_comment_text(notes)
    intent = _compose_intent_fields(rec)
    allow_f = coerce_allow_fictional_experience(
        rec.get("allow_fictional_experience"), default=True
    )
    gen = build_fn or build_content_opportunities
    try:
        from app.services.body_analysis_service import analyze_bundle_body

        # M9：选题前触发正文分析并落盘；写作阶段走同一缓存入口 → 零重复
        gen_kwargs: Dict[str, Any] = {
            "research_subject": intent["research_subject"],
            "task_goal": intent["task_goal"],
            "content_angle": intent["content_angle"],
            # M11-0a→b：把创作目标与研究请求接到选题 LLM（此前选题层只拿到 task_goal）
            "creation_goal": intent["creation_goal"],
            "research_request": intent["research_request"],
            "user_feedback": user_feedback or "",
            "allow_fictional_experience": allow_f,
            "use_llm": build_fn is None,
        }
        if build_fn is None:
            gen_kwargs["body_analyze_fn"] = analyze_bundle_body
            gen_kwargs["persist"] = True
        pack = gen(notes, **gen_kwargs)
        if not isinstance(pack, OpportunityPack):
            raise TypeError("build_fn must return OpportunityPack")
    except DirectTaskInsightsError:
        raise
    except Exception as e:
        raise DirectTaskInsightsError(
            "insights_failed",
            f"选题机会整理失败：{e}",
            task=_public_from_rec(rec),
        ) from e

    pack = _apply_no_comment_audience_guard(
        pack, materials_with_comment_text=with_comments
    )
    # 再截断保证 ≤3 且条条有 evidence
    filtered: List[ContentOpportunity] = []
    for o in pack.opportunities or []:
        evs = [e for e in (o.evidence or []) if (e.text or "").strip()]
        if not evs or not (o.title or "").strip():
            continue
        o.evidence = evs
        filtered.append(o)
        if len(filtered) >= 3:
            break
    pack.opportunities = filtered

    snapshot, candidates = pack_to_direct_payload(
        pack,
        task_id=rec["task_id"],
        run_id=run_id,
        notes=notes,
        materials_with_comment_text=with_comments,
        user_feedback=user_feedback or "",
    )
    if not candidates and not snapshot.get("gaps"):
        snapshot["gaps"] = ["当前材料不足以支持可靠的创作选题推荐。"]
    return snapshot, candidates, run_id


def prepare_direct_insights(
    task_id: str,
    *,
    user_feedback: str = "",
    build_fn: Optional[BuildOppFn] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """
    整理研究发现并生成 ≤3 候选。
    成功后才替换候选；失败不改旧态。
    """
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskInsightsError("task_not_found", "Direct 任务不存在或 id 无效")

    stage = rec.get("stage") or ""
    if stage not in _POST_READY_STAGES:
        raise DirectTaskInsightsError(
            "invalid_stage",
            f"当前阶段 {stage} 还不能整理研究发现（需先完成采集）。",
            task=_public_from_rec(rec),
        )

    if (
        not force
        and not (user_feedback or "").strip()
        and rec.get("research_snapshot")
        and rec.get("angle_candidates") is not None
        and stage in ("insights_ready", "angle_selection", "angle_confirmed")
        and (rec.get("research_snapshot") or {}).get("engine") == "content_opportunity"
    ):
        # 已有本引擎结果且无新反馈：直接返回（含空候选）
        return {
            "task": _public_from_rec(rec),
            "research_snapshot": rec.get("research_snapshot"),
            "angle_candidates": list(rec.get("angle_candidates") or []),
            "angle_snapshot": rec.get("angle_snapshot"),
            "angle_confirmed_at": rec.get("angle_confirmed_at"),
        }

    # 先完整生成，成功后再写盘（失败保留旧候选/确认）
    snapshot, candidates, _run_id = _build_from_task_materials(
        rec, user_feedback=user_feedback or "", build_fn=build_fn
    )

    rec["research_snapshot"] = snapshot
    rec["angle_candidates"] = candidates
    # 成功替换后：旧确认一律失效（含空候选）
    rec["angle_snapshot"] = None
    rec["angle_confirmed_at"] = None
    rec["stage"] = "angle_selection" if candidates else "insights_ready"
    rec["error"] = None
    save_task(rec)

    return {
        "task": _public_from_rec(rec),
        "research_snapshot": snapshot,
        "angle_candidates": candidates,
        "angle_snapshot": None,
        "angle_confirmed_at": None,
    }


def adjust_direct_angles(
    task_id: str,
    *,
    feedback: str,
    build_fn: Optional[BuildOppFn] = None,
) -> Dict[str, Any]:
    """自然语言调整：复用机会服务的 user_feedback；失败保留旧态。"""
    fb = (feedback or "").strip()
    if not fb:
        raise DirectTaskInsightsError("empty_feedback", "请先说明想怎么调整选题")
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskInsightsError("task_not_found", "Direct 任务不存在或 id 无效")
    if rec.get("stage") not in (
        "results_ready",
        "insights_ready",
        "angle_selection",
        "angle_confirmed",
    ):
        raise DirectTaskInsightsError(
            "invalid_stage",
            "当前还不能调整选题（需先有研究结果）。",
            task=_public_from_rec(rec),
        )
    # 不预先清确认；由 prepare 成功写盘时再清
    return prepare_direct_insights(
        task_id,
        user_feedback=fb,
        build_fn=build_fn,
        force=True,
    )


def confirm_direct_angle(
    task_id: str,
    *,
    angle_id: Optional[str] = None,
    custom_title: Optional[str] = None,
    custom_angle: Optional[str] = None,
    user_note: Optional[str] = None,
) -> Dict[str, Any]:
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskInsightsError("task_not_found", "Direct 任务不存在或 id 无效")
    if rec.get("stage") not in (
        "insights_ready",
        "angle_selection",
        "angle_confirmed",
        "results_ready",
    ):
        raise DirectTaskInsightsError(
            "invalid_stage",
            "当前阶段不能确认选题。",
            task=_public_from_rec(rec),
        )

    candidates = list(rec.get("angle_candidates") or [])
    aid = (angle_id or "").strip()
    custom_t = (custom_title or "").strip()
    custom_a = (custom_angle or "").strip()
    note = (user_note or "").strip()

    snapshot: Optional[Dict[str, Any]] = None
    if aid:
        match = next((c for c in candidates if isinstance(c, dict) and c.get("angle_id") == aid), None)
        if not match:
            raise DirectTaskInsightsError(
                "angle_not_found",
                "候选选题不存在或不属于当前任务。",
                task=_public_from_rec(rec),
            )
        opp = match.get("opportunity") if isinstance(match.get("opportunity"), dict) else None
        if not opp:
            # 兼容：从候选字段拼装完整快照
            opp = {
                "index": 0,
                "title": match.get("title") or "",
                "audience_need": match.get("angle") or "",
                "novelty": match.get("why") or "",
                "limitations": match.get("caution") or "",
                "claim_type": "interpretation",
                "evidence_strength": "medium",
                "evidence": [
                    {
                        "note_id": e.get("note_id") or "",
                        "note_title": e.get("note_title") or "",
                        "kind": e.get("kind") or "body",
                        "text": e.get("quote") or "",
                    }
                    for e in (match.get("evidence") or [])
                    if isinstance(e, dict)
                ],
            }
        # 确认时再次要求有 evidence
        ev_ok = [e for e in (opp.get("evidence") or []) if str(e.get("text") or "").strip()]
        if not ev_ok and not (custom_t or custom_a):
            raise DirectTaskInsightsError(
                "angle_no_evidence",
                "该候选缺少有效证据，不能确认。",
                task=_public_from_rec(rec),
            )
        writer_block = format_selected_opportunity_block(opp)
        snapshot = {
            "angle_id": match.get("angle_id"),
            "title": match.get("title") or opp.get("title") or "",
            "angle": match.get("angle") or opp.get("audience_need") or "",
            "why": match.get("why") or opp.get("novelty") or "",
            "evidence_note": match.get("evidence_note") or "",
            "caution": match.get("caution") or opp.get("limitations") or "",
            "evidence": list(match.get("evidence") or []),
            "opportunity": opp,
            "writer_opportunity_block": writer_block,
            "source": "candidate",
            "user_note": note,
            "is_custom": False,
        }
    elif custom_t or custom_a:
        title = custom_t or custom_a
        snapshot = {
            "angle_id": f"ang_custom_{(task_id or '')[-8:]}_{uuid.uuid4().hex[:6]}",
            "title": _clip(title, 80),
            "angle": _clip(custom_a or custom_t, 200),
            "why": "用户自行提出的创作选题。",
            "evidence_note": "该选题由用户提出；请自行核对是否与本次研究材料一致。",
            "caution": "自定义选题未必有充分研究依据，写稿时避免把未证实观点写成研究发现。",
            "evidence": [],
            "opportunity": {
                "index": 0,
                "title": _clip(title, 80),
                "audience_need": _clip(custom_a or custom_t, 200),
                "novelty": "用户自定义",
                "limitations": "无自动证据绑定",
                "claim_type": "hypothesis",
                "evidence_strength": "weak",
                "evidence": [],
            },
            "writer_opportunity_block": "",
            "source": "custom",
            "user_note": note,
            "is_custom": True,
        }
    else:
        raise DirectTaskInsightsError(
            "missing_angle",
            "请选择一个推荐选题，或输入自己的选题。",
            task=_public_from_rec(rec),
        )

    rec["angle_snapshot"] = snapshot
    rec["angle_confirmed_at"] = _utc_now()
    rec["stage"] = "angle_confirmed"
    rec["error"] = None
    save_task(rec)
    return {
        "task": _public_from_rec(rec),
        "research_snapshot": rec.get("research_snapshot"),
        "angle_candidates": list(rec.get("angle_candidates") or []),
        "angle_snapshot": snapshot,
        "angle_confirmed_at": rec.get("angle_confirmed_at"),
    }


def get_direct_insights(task_id: str) -> Dict[str, Any]:
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskInsightsError("task_not_found", "Direct 任务不存在或 id 无效")
    return {
        "task": _public_from_rec(rec),
        "research_snapshot": rec.get("research_snapshot"),
        "angle_candidates": list(rec.get("angle_candidates") or []),
        "angle_snapshot": rec.get("angle_snapshot"),
        "angle_confirmed_at": rec.get("angle_confirmed_at"),
    }


# ── 兼容旧测试符号（阶段 A 后内核已替换；保留最小表面以免误导 import）──
class DirectEvidenceRef:  # pragma: no cover
    pass


class DirectFinding:  # pragma: no cover
    pass


class DirectAngleCandidate:  # pragma: no cover
    pass


class DirectInsightsLLMOut:  # pragma: no cover
    pass


def _dedupe_angles(angles, *, max_n: int = 3):  # pragma: no cover
    return list(angles or [])[:max_n]
