# -*- coding: utf-8 -*-
"""
阶段三：Direct 表达策略 LIVE A/B

A = 全局 Prompt + 当前 Authenticity，无策略
B = Direct 实验 Prompt + 当前 Authenticity + 结构化表达策略

同冻结输入；generate_topics LIVE 记录；正文使用同一 confirmed topic。
不改策略服务/架构/Prompt；不跑 Critic。
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate

from app.core.config import settings
from app.models.schemas import (
    ContentGenerateRequest,
    ContentGenerateResponse,
    NoteItem,
    OpportunityCandidate,
    TopicGenerateRequest,
)
from app.services.analysis_service import analyze_notes
from app.services.content_opportunity import format_selected_opportunity_block
from app.services.content_service import (
    DEFAULT_CONTENT_PROMPT_PATH,
    generate_contents,
    load_prompt_template,
)
from app.services.direct_expression_strategy import (
    build_strategy_input_snapshot,
    decide_expression_strategy,
    decision_to_trace_dict,
    format_strategy_constraint_block,
)
from app.services.direct.insights_service import items_to_note_items
from app.services.experience_confirmation import DIRECT_AUTHENTICITY_BLOCK
from app.services.research.run_store import load_result
from app.services.topic_service import generate_topics
from app.services.writing_ammo import WritingAmmoPack, build_writing_ammo
from app.services.writing_intent import (
    compose_ammo_goal,
    format_task_context,
    merge_writing_context_blocks,
)

# 阶段四后历史实验 Prompt 已从 app/prompts/ 删除；按需从冻结副本还原以保证本脚本可复现。
from archived_exp_prompt import ensure_exp_prompt

DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH = ensure_exp_prompt()

OUT = ROOT / "data" / "debug" / "direct_expression_strategy_ab_s3"
R2_FREEZE = ROOT / "data" / "debug" / "direct_writer_prompt_ab_r2" / "frozen_inputs"

CASES: List[Dict[str, Any]] = [
    {
        "case_id": "neutral_ln2_design",
        "freeze": "neutral_ln2_design.json",
        "order": ["A", "B"],
        "role": "neutral_core_candidate",
        "counts_for_core_threshold": True,
    },
    {
        "case_id": "neutral_vocaloid_release",
        "freeze": "neutral_vocaloid_release.json",
        "order": ["B", "A"],
        "role": "neutral_core_candidate",
        "counts_for_core_threshold": True,
    },
    {
        "case_id": "game_recommendation",
        "freeze": "game_recommendation.json",
        "order": ["A", "B"],
        "role": "tool_or_feature_aux",
        "counts_for_core_threshold": False,
        "note": "topic 含第一人称钩子；作泛化观察，非核心中性门槛唯一依据",
    },
    {
        "case_id": "travel_guide",
        "freeze": "travel_guide.json",
        "order": ["B", "A"],
        "role": "guide_boundary",
        "counts_for_core_threshold": False,
        "prior_warning": "强实测/体验先验；可能 INCONCLUSIVE",
    },
    {
        "case_id": "co_living",
        "freeze": "co_living.json",
        "order": ["A", "B"],
        "role": "resonance_aux",
        "counts_for_core_threshold": False,
    },
    {
        "case_id": "workplace",
        "freeze": "workplace.json",
        "order": ["B", "A"],
        "role": "resonance_aux",
        "counts_for_core_threshold": False,
    },
]


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha_text(t: str) -> str:
    return hashlib.sha256((t or "").encode("utf-8")).hexdigest()


def _sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _load_json(p: Path) -> Dict[str, Any]:
    return json.loads(p.read_text(encoding="utf-8"))


def _dump(p: Path, obj: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _notes_from_run(run_id: str) -> Tuple[List[NoteItem], Dict[str, Any]]:
    payload = load_result(run_id) or {}
    items = payload.get("items") or []
    notes = items_to_note_items(items, max_notes=8)
    meta = {
        "run_id": run_id,
        "item_count": len(items) if isinstance(items, list) else 0,
        "note_count": len(notes),
        "note_titles": [n.title for n in notes],
        "material_mark": "REAL_CRAWL_REUSED",
    }
    return notes, meta


def _opp_candidate(snap: Optional[Dict[str, Any]]) -> Optional[OpportunityCandidate]:
    if not isinstance(snap, dict) or not str(snap.get("title") or "").strip():
        return None
    return OpportunityCandidate.model_validate(snap)


def _render_prompt(req: ContentGenerateRequest) -> str:
    template = load_prompt_template(getattr(req, "prompt_template_path", None))
    parser = PydanticOutputParser(pydantic_object=ContentGenerateResponse)
    prompt = ChatPromptTemplate.from_template(template)
    msgs = prompt.format_messages(
        count=req.count,
        topic=req.topic,
        reason=req.reason,
        audience=req.audience,
        tone=req.tone,
        audience_insights=(req.audience_insights or "").strip()
        or "（无写作素材包）",
        task_context=(req.task_context or "").strip() or "（无任务上下文）",
        format_instructions=parser.get_format_instructions(),
    )
    return "\n\n".join(getattr(m, "content", str(m)) for m in msgs)


def _build_base_context(frozen: Dict[str, Any]) -> str:
    intent = format_task_context(
        research_subject=frozen.get("subject") or "",
        task_goal=frozen.get("task_goal") or "",
        content_angle=frozen.get("content_angle") or "",
    )
    aligned = merge_writing_context_blocks(
        frozen.get("aligned_base") or "",
        DIRECT_AUTHENTICITY_BLOCK,
    )
    opp_block = ""
    snap = frozen.get("opportunity_snapshot")
    if isinstance(snap, dict) and str(snap.get("title") or "").strip():
        try:
            opp_block = format_selected_opportunity_block(snap) or ""
        except Exception:
            opp_block = ""
    return merge_writing_context_blocks(aligned, intent, opp_block)


def prepare_case(case_meta: Dict[str, Any]) -> Dict[str, Any]:
    src = R2_FREEZE / case_meta["freeze"]
    if not src.exists():
        return {
            "case_id": case_meta["case_id"],
            "status": "NOT_AVAILABLE",
            "reason": f"缺少冻结文件 {src}",
            **case_meta,
        }
    raw = _load_json(src)
    run_id = str(raw.get("run_id") or "").strip()
    if not run_id:
        return {
            "case_id": case_meta["case_id"],
            "status": "NOT_AVAILABLE",
            "reason": "冻结输入缺少 run_id，无法加载 NoteBundle",
            **case_meta,
        }
    try:
        notes, notes_meta = _notes_from_run(run_id)
    except Exception as e:
        return {
            "case_id": case_meta["case_id"],
            "status": "NOT_AVAILABLE",
            "reason": f"加载 research_run 失败: {e}",
            **case_meta,
        }
    if not notes:
        return {
            "case_id": case_meta["case_id"],
            "status": "NOT_AVAILABLE",
            "reason": "NoteItems 为空，不伪造材料",
            **case_meta,
        }

    frozen = {
        "case_id": case_meta["case_id"],
        "status": "ok",
        "marks": ["REAL_CRAWL_REUSED", "LIVE_LLM_ON_TOPICS", "LIVE_LLM_ON_STRATEGY", "LIVE_LLM_ON_WRITER"],
        "role": case_meta.get("role"),
        "counts_for_core_threshold": case_meta.get("counts_for_core_threshold"),
        "prior_warning": case_meta.get("prior_warning"),
        "note": case_meta.get("note"),
        "order": case_meta["order"],
        "source_freeze": str(src.relative_to(ROOT)).replace("\\", "/"),
        "frozen_at": _utc(),
        "task_id": raw.get("task_id"),
        "run_id": run_id,
        "subject": raw.get("subject") or "",
        "task_goal": raw.get("task_goal") or "",
        "content_angle": raw.get("content_angle") or "",
        "audience": raw.get("audience") or "大学生女性",
        "tone": raw.get("tone") or "",
        "creator_experience": raw.get("creator_experience") or "",
        "writing_constraints": raw.get("writing_constraints") or "",
        "aligned_base": raw.get("aligned_base") or "",
        "opportunity_snapshot": raw.get("opportunity_snapshot"),
        # 正文对照使用的最终确认选题（冻结，A/B 相同）
        "confirmed_topic": raw.get("topic") or "",
        "confirmed_reason": raw.get("reason") or "",
        "classification": raw.get("classification"),
        "notes_meta": notes_meta,
        "model": {
            "openai_model": settings.openai_model,
            "openai_temperature": settings.openai_temperature,
            "openai_base_url": settings.openai_base_url,
        },
        "prompt_sha": {
            "global": _sha_file(ROOT / DEFAULT_CONTENT_PROMPT_PATH),
            "direct_exp": _sha_file(ROOT / DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH),
            "authenticity": _sha_text(DIRECT_AUTHENTICITY_BLOCK),
        },
    }
    if not frozen["confirmed_topic"]:
        frozen["status"] = "NOT_AVAILABLE"
        frozen["reason"] = "冻结包缺少 confirmed topic"
    frozen["_notes"] = notes
    return frozen


def run_shared_topics(frozen: Dict[str, Any]) -> Dict[str, Any]:
    notes: List[NoteItem] = frozen["_notes"]
    base_ctx = _build_base_context(frozen)
    ammo_goal = compose_ammo_goal(
        research_subject=frozen["subject"],
        task_goal=frozen["task_goal"],
        content_angle=frozen["content_angle"],
    )
    analysis = analyze_notes(notes)
    try:
        ammo = build_writing_ammo(
            notes, audience=frozen["audience"], goal=ammo_goal
        )
    except Exception as e:
        ammo = WritingAmmoPack(degraded=[f"ammo_build_fail:{type(e).__name__}"])
    insights = ammo.prompt_block or ""
    started = time.perf_counter()
    topics = generate_topics(
        TopicGenerateRequest(
            summary=analysis.summary,
            top_keywords=analysis.top_keywords,
            top_tags=analysis.top_tags,
            title_patterns=analysis.title_patterns,
            insight_points=analysis.insight_points,
            audience=frozen["audience"],
            count=1,
            audience_insights=insights,
            task_context=base_ctx,
        )
    )
    elapsed = int((time.perf_counter() - started) * 1000)
    live_topic = topics.topics[0] if topics.topics else None
    return {
        "mark": "LIVE_LLM_ON_TOPICS",
        "elapsed_ms": elapsed,
        "audience_insights": insights,
        "ammo": ammo.to_dict(),
        "analysis_summary": analysis.summary,
        "live_topics": topics.model_dump(mode="json") if hasattr(topics, "model_dump") else {},
        "live_topic_title": (live_topic.title if live_topic else ""),
        "live_topic_reason": (live_topic.reason if live_topic else ""),
        "confirmed_topic": frozen["confirmed_topic"],
        "confirmed_reason": frozen["confirmed_reason"],
        "note": "正文 A/B 使用 confirmed_topic；live_topics 仅作差异证据",
        "base_task_context": base_ctx,
    }


def run_variant_A(frozen: Dict[str, Any], shared: Dict[str, Any]) -> Dict[str, Any]:
    base_ctx = shared["base_task_context"]
    insights = shared["audience_insights"]
    tone = (frozen.get("tone") or "").strip() or "真实分享"
    req = ContentGenerateRequest(
        topic=frozen["confirmed_topic"],
        reason=frozen["confirmed_reason"],
        audience=frozen["audience"],
        tone=tone,
        count=1,
        audience_insights=insights,
        task_context=base_ctx,
        prompt_template_path=None,  # 全局
    )
    actual_prompt = _render_prompt(req)
    started = time.perf_counter()
    status, err, out, raw = "ok", None, {}, {}
    try:
        resp = generate_contents(req)
        raw = resp.model_dump(mode="json")
        out = (raw.get("contents") or [{}])[0]
    except Exception as e:
        status, err = "error", f"{type(e).__name__}: {e}"
    return {
        "variant": "A",
        "mark": "LIVE_LLM_ON_WRITER",
        "status": status,
        "error": err,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "template_path": DEFAULT_CONTENT_PROMPT_PATH,
        "has_strategy": False,
        "tone": tone,
        "actual_prompt_sha256": _sha_text(actual_prompt),
        "actual_prompt": actual_prompt,
        "output": out,
        "raw_response": raw,
        "request": req.model_dump(mode="json"),
    }


def run_variant_B(frozen: Dict[str, Any], shared: Dict[str, Any]) -> Dict[str, Any]:
    base_ctx = shared["base_task_context"]
    insights = shared["audience_insights"]
    tone = (frozen.get("tone") or "").strip() or "由表达策略与任务决定"
    opp = frozen.get("opportunity_snapshot") or {}
    opp_summary = " | ".join(
        str(opp.get(k) or "").strip()
        for k in ("title", "audience_need", "novelty", "limitations")
        if str(opp.get(k) or "").strip()
    )
    input_snap = build_strategy_input_snapshot(
        topic=frozen["confirmed_topic"],
        reason=frozen["confirmed_reason"],
        task_goal=frozen["task_goal"],
        content_angle=frozen["content_angle"],
        tone=tone,
        audience=frozen["audience"],
        research_subject=frozen["subject"],
        creator_experience=frozen.get("creator_experience") or "",
        audience_insights=insights,
        opportunity_summary=opp_summary,
    )
    decision = decide_expression_strategy(
        topic=frozen["confirmed_topic"],
        reason=frozen["confirmed_reason"],
        task_goal=frozen["task_goal"],
        content_angle=frozen["content_angle"],
        tone=tone,
        audience=frozen["audience"],
        research_subject=frozen["subject"],
        creator_experience=frozen.get("creator_experience") or "",
        audience_insights=insights,
        opportunity_summary=opp_summary,
    )
    strategy_trace = decision_to_trace_dict(decision, input_snapshot=input_snap)
    strategy_block = format_strategy_constraint_block(decision.strategy)
    task_context = merge_writing_context_blocks(base_ctx, strategy_block)
    req = ContentGenerateRequest(
        topic=frozen["confirmed_topic"],
        reason=frozen["confirmed_reason"],
        audience=frozen["audience"],
        tone=tone,
        count=1,
        audience_insights=insights,
        task_context=task_context,
        prompt_template_path=DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH,
    )
    actual_prompt = _render_prompt(req)
    started = time.perf_counter()
    status, err, out, raw = "ok", None, {}, {}
    try:
        resp = generate_contents(req)
        raw = resp.model_dump(mode="json")
        out = (raw.get("contents") or [{}])[0]
    except Exception as e:
        status, err = "error", f"{type(e).__name__}: {e}"
    return {
        "variant": "B",
        "mark": ["LIVE_LLM_ON_STRATEGY", "LIVE_LLM_ON_WRITER"],
        "status": status,
        "error": err,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "template_path": DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH,
        "has_strategy": True,
        "tone": tone,
        "strategy_trace": strategy_trace,
        "actual_prompt_sha256": _sha_text(actual_prompt),
        "actual_prompt": actual_prompt,
        "output": out,
        "raw_response": raw,
        "request": req.model_dump(mode="json"),
        "task_context_has_strategy": "【Direct 表达策略" in task_context,
    }


def main() -> None:
    for sub in [
        "frozen_inputs",
        "topic_generation",
        "strategy_outputs",
        "prompt_snapshots",
        "raw_outputs",
        "blind_review",
        "case_comparisons",
        "execution_logs",
    ]:
        (OUT / sub).mkdir(parents=True, exist_ok=True)

    # prompt snapshots
    g = ROOT / DEFAULT_CONTENT_PROMPT_PATH
    e = ROOT / DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH
    (OUT / "prompt_snapshots" / "A_global_prompt.txt").write_text(
        g.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (OUT / "prompt_snapshots" / "B_direct_exp_prompt.txt").write_text(
        e.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (OUT / "prompt_snapshots" / "authenticity_current.txt").write_text(
        DIRECT_AUTHENTICITY_BLOCK, encoding="utf-8"
    )
    _dump(
        OUT / "prompt_snapshots" / "sha256.json",
        {
            "A_global": _sha_file(g),
            "B_direct_exp": _sha_file(e),
            "authenticity_current": _sha_text(DIRECT_AUTHENTICITY_BLOCK),
        },
    )

    log_path = OUT / "execution_logs" / "execution_log.jsonl"
    results = []
    with log_path.open("w", encoding="utf-8") as log_fh:
        for case_meta in CASES:
            cid = case_meta["case_id"]
            print(f"==> prepare {cid}", flush=True)
            frozen = prepare_case(case_meta)
            # strip notes before saving freeze json
            notes = frozen.pop("_notes", None)
            _dump(OUT / "frozen_inputs" / f"{cid}.json", {k: v for k, v in frozen.items() if k != "_notes"})
            if frozen.get("status") != "ok":
                print(f"  SKIP {frozen.get('reason')}", flush=True)
                results.append(frozen)
                log_fh.write(json.dumps({**frozen, "ts": _utc()}, ensure_ascii=False) + "\n")
                continue
            frozen["_notes"] = notes

            print(f"  topics LIVE…", flush=True)
            try:
                shared = run_shared_topics(frozen)
            except Exception as e:
                rec = {
                    "case_id": cid,
                    "status": "ERROR",
                    "error": f"topics: {e}",
                    "traceback": traceback.format_exc(),
                }
                results.append(rec)
                log_fh.write(json.dumps({**rec, "ts": _utc()}, ensure_ascii=False) + "\n")
                print(f"  ERROR topics {e}", flush=True)
                continue
            _dump(OUT / "topic_generation" / f"{cid}.json", shared)

            pair: Dict[str, Any] = {
                "case_id": cid,
                "order": frozen["order"],
                "confirmed_topic": frozen["confirmed_topic"],
                "marks": frozen["marks"],
            }
            for variant in frozen["order"]:
                print(f"  {variant} LIVE…", flush=True)
                try:
                    if variant == "A":
                        out = run_variant_A(frozen, shared)
                    else:
                        out = run_variant_B(frozen, shared)
                except Exception as e:
                    out = {
                        "variant": variant,
                        "status": "error",
                        "error": f"{type(e).__name__}: {e}",
                        "traceback": traceback.format_exc(),
                    }
                # persist
                case_dir = OUT / "raw_outputs" / cid
                case_dir.mkdir(parents=True, exist_ok=True)
                prompt_text = out.pop("actual_prompt", "")
                if prompt_text:
                    (case_dir / f"{variant}_actual_prompt.txt").write_text(
                        prompt_text, encoding="utf-8"
                    )
                if variant == "B" and out.get("strategy_trace"):
                    _dump(
                        OUT / "strategy_outputs" / f"{cid}.json",
                        out["strategy_trace"],
                    )
                _dump(case_dir / f"{variant}_response.json", out)
                pair[variant] = {
                    "status": out.get("status"),
                    "error": out.get("error"),
                    "elapsed_ms": out.get("elapsed_ms"),
                    "output": out.get("output"),
                    "prompt_sha256": out.get("actual_prompt_sha256"),
                    "has_strategy": out.get("has_strategy"),
                    "task_context_has_strategy": out.get("task_context_has_strategy"),
                    "strategy_status": (out.get("strategy_trace") or {}).get("status"),
                    "strategy_genre": ((out.get("strategy_trace") or {}).get("strategy") or {}).get(
                        "genre"
                    ),
                    "strategy_stance": ((out.get("strategy_trace") or {}).get("strategy") or {}).get(
                        "stance"
                    ),
                }
                log_fh.write(
                    json.dumps(
                        {
                            "ts": _utc(),
                            "case_id": cid,
                            "variant": variant,
                            "status": out.get("status"),
                            "error": out.get("error"),
                            "elapsed_ms": out.get("elapsed_ms"),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                log_fh.flush()
                print(
                    f"  {cid} {variant}: {out.get('status')} {out.get('elapsed_ms')}ms",
                    flush=True,
                )

            _dump(OUT / "raw_outputs" / cid / "pair_summary.json", pair)
            # extract for blind review
            _dump(
                OUT / "blind_review" / f"{cid}_bodies.json",
                {
                    "case_id": cid,
                    "confirmed_topic": frozen["confirmed_topic"],
                    "X": (pair.get("A") or {}).get("output"),
                    "Y": (pair.get("B") or {}).get("output"),
                    "note": "盲评时请先看 X/Y，勿看 variant 标签；X=A Y=B 仅存档用",
                    "mapping_hidden_until_round2": {"X": "A", "Y": "B"},
                },
            )
            results.append(pair)

    _dump(
        OUT / "execution_logs" / "run_manifest.json",
        {
            "finished_at": _utc(),
            "model": settings.openai_model,
            "cases": [
                {
                    "case_id": r.get("case_id"),
                    "status": r.get("status")
                    or (
                        "COMPARED"
                        if (r.get("A") or {}).get("status") == "ok"
                        and (r.get("B") or {}).get("status") == "ok"
                        else "PARTIAL_OR_FAILED"
                    ),
                    "A": (r.get("A") or {}).get("status"),
                    "B": (r.get("B") or {}).get("status"),
                }
                for r in results
            ],
        },
    )
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
