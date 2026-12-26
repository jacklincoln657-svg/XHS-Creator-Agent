# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 3：为 2 个新增案例冻结选题与策略（4 次 LLM 调用）

复用阶段三的 generate_topics + decide_expression_strategy 调用路径，
产出与 s3/strategy_outputs 同样结构的策略快照，写入 frozen/cases/{case}.json。

若任一案例策略 status != ok → 标记未验证，不强行用（按 §5.4 降级）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import (
    CASES,
    FROZEN_CASES,
    log,
    read_json,
    sha_text,
    utc_now,
    write_json,
)

from app.models.schemas import TopicGenerateRequest
from app.services.analysis_service import analyze_notes
from app.services.direct_expression_strategy import (
    ExpressionStrategy,
    build_strategy_input_snapshot,
    decide_expression_strategy,
    decision_to_trace_dict,
    format_strategy_constraint_block,
)
from app.services.topic_service import generate_topics

NEW_CASES = [c for c in CASES if c["source"] == "new_candidate"]


def main() -> int:
    for c in NEW_CASES:
        cid = c["case_id"]
        case_path = FROZEN_CASES / f"{cid}.json"
        if not case_path.exists():
            log(f"!! {cid}: 冻结包不存在（需先跑步骤 1-2）→ 中止")
            return 2
        case = read_json(case_path)

        run_id = case["run_id"]
        from app.services.research.run_store import load_result
        from app.services.direct.insights_service import items_to_note_items

        payload = load_result(run_id) or {}
        notes = items_to_note_items(payload.get("items") or [], max_notes=8)
        if not notes:
            log(f"!! {cid}: NoteItems 为空 → 标记未验证")
            case["strategy_status"] = "unverified"
            case["verified"] = False
            case["unverified_reason"] = "NoteItems 为空"
            write_json(case_path, case)
            continue

        insights = (
            ROOT / "data/debug/creation_quality_stage5/frozen/frozen_insights"
            f"/{cid}.txt"
        ).read_text(encoding="utf-8")

        # 复用冻结包里的 aligned_base（已含写稿要求 + Authenticity 块）
        from stage5_common import build_base_context

        base_ctx = build_base_context(case)

        # ---- 选题（1 次调用）----
        analysis = analyze_notes(notes)
        t0 = time.perf_counter()
        try:
            topics = generate_topics(
                TopicGenerateRequest(
                    summary=analysis.summary,
                    top_keywords=analysis.top_keywords,
                    top_tags=analysis.top_tags,
                    title_patterns=analysis.title_patterns,
                    insight_points=analysis.insight_points,
                    audience=case["audience"],
                    count=1,
                    audience_insights=insights,
                    task_context=base_ctx,
                )
            )
            topic = topics.topics[0] if topics.topics else None
        except Exception as e:
            log(f"!! {cid}: 选题生成失败 {type(e).__name__}: {e} → 标记未验证")
            case["strategy_status"] = "unverified"
            case["verified"] = False
            case["unverified_reason"] = f"topic_gen_failed: {type(e).__name__}"
            write_json(case_path, case)
            continue
        topic_ms = int((time.perf_counter() - t0) * 1000)

        if not topic or not (topic.title or "").strip():
            log(f"!! {cid}: 选题为空 → 标记未验证")
            case["strategy_status"] = "unverified"
            case["verified"] = False
            case["unverified_reason"] = "empty_topic"
            write_json(case_path, case)
            continue

        log(
            f"  {cid}: 选题已生成（{topic_ms}ms）→ {topic.title!r}"
        )

        # ---- 策略（1 次调用）----
        tone_for_strategy = case.get("frozen_tone") or ""
        opp_summary = ""
        input_snap = build_strategy_input_snapshot(
            topic=topic.title,
            reason=topic.reason,
            task_goal=case["task_goal"],
            content_angle=case["content_angle"],
            tone=tone_for_strategy,
            audience=case["audience"],
            research_subject=case["subject"],
            creator_experience=case.get("creator_experience") or "",
            audience_insights=insights,
            opportunity_summary=opp_summary,
        )
        t0 = time.perf_counter()
        try:
            decision = decide_expression_strategy(
                topic=topic.title,
                reason=topic.reason,
                task_goal=case["task_goal"],
                content_angle=case["content_angle"],
                tone=tone_for_strategy,
                audience=case["audience"],
                research_subject=case["subject"],
                creator_experience=case.get("creator_experience") or "",
                audience_insights=insights,
                opportunity_summary=opp_summary,
            )
        except Exception as e:
            log(f"!! {cid}: 策略生成异常 {type(e).__name__}: {e} → 标记未验证")
            case["strategy_status"] = "unverified"
            case["verified"] = False
            case["unverified_reason"] = f"strategy_failed: {type(e).__name__}"
            write_json(case_path, case)
            continue
        strat_ms = int((time.perf_counter() - t0) * 1000)

        trace = decision_to_trace_dict(decision, input_snapshot=input_snap)
        strategy = decision.strategy
        log(
            f"  {cid}: 策略已生成（{strat_ms}ms）status={decision.status} "
            f"genre={strategy.genre} stance={strategy.stance} fpp={strategy.first_person_policy}"
        )

        if decision.status != "ok":
            log(f"!! {cid}: 策略 status={decision.status}（降级）→ 标记未验证")
            case["strategy_status"] = decision.status
            case["verified"] = False
            case["unverified_reason"] = f"strategy_degraded: {decision.degraded_reason}"
            case["confirmed_topic"] = topic.title
            case["confirmed_reason"] = topic.reason
            write_json(case_path, case)
            continue

        # 校验策略块可重建
        block = format_strategy_constraint_block(strategy)
        rebuilt = format_strategy_constraint_block(
            ExpressionStrategy.model_validate(strategy.model_dump(mode="json"))
        )
        if block != rebuilt:
            log(f"!! {cid}: 策略块重建不一致 → 中止")
            return 3

        case["confirmed_topic"] = topic.title
        case["confirmed_reason"] = topic.reason
        case["strategy"] = strategy.model_dump(mode="json")
        case["strategy_constraint_block"] = block
        case["strategy_status"] = decision.status
        case["strategy_source"] = "stage5_frozen"
        case["strategy_trace"] = trace
        case["topic_generation_elapsed_ms"] = topic_ms
        case["strategy_elapsed_ms"] = strat_ms
        case["verified"] = True
        case["frozen_at"] = utc_now()
        write_json(case_path, case)
        log(f"  {cid}: 策略冻结完成（block {len(block)} chars, sha {sha_text(block)[:12]}）")

    log("步骤 3 完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
