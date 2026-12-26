# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 1-2：补齐 on-demand 评论分析 + 冻结素材包 + 一致性断言

步骤 1：build_writing_ammo(persist_snapshot=True) 触发缺失快照的评论分析（≤9 次调用）
步骤 2：冻结 frozen_insights/{case}.txt，并做「双构建一致性」断言

任何断言失败即停止，不跳步。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import (
    CASES,
    FROZEN,
    FROZEN_CASES,
    FROZEN_INSIGHTS,
    S3_FROZEN,
    load_notes,
    load_s3_case,
    log,
    read_json,
    sha_text,
    utc_now,
    write_json,
)

from app.services.writing_ammo import build_writing_ammo
from app.services.writing_intent import compose_ammo_goal

NEW_CASE_IDS = [c["case_id"] for c in CASES if c["source"] == "new_candidate"]


def build_case_meta(case: Dict[str, Any]) -> Dict[str, Any]:
    """统一两种来源的 case 元信息。"""
    if case["source"] == "s3_frozen":
        return load_s3_case(case["case_id"])
    return {
        "case_id": case["case_id"],
        "source": "new_candidate",
        "run_id": case["run_id"],
        "task_id": case["task_id"],
        "subject": case["subject"],
        "task_goal": case["task_goal"],
        "content_angle": case["content_angle"],
        "audience": case["audience"],
        "tone": case["tone"],
        "creator_experience": "",
        "writing_constraints": "",
        "aligned_base": f"【写稿要求】\n{case['task_goal']}\n\n【已确认机会（Direct 存档块）】",
        "opportunity_snapshot": None,
        "confirmed_topic": "",
        "confirmed_reason": "",
        "classification": None,
        "strategy": None,
        "strategy_status": "pending",
        "strategy_constraint_block": "",
        "strategy_source": "to_be_frozen_step3",
        "genre_slot": case["genre_slot"],
        "counts_for_core": case.get("counts_for_core", False),
    }


def main() -> int:
    FROZEN.mkdir(parents=True, exist_ok=True)
    FROZEN_CASES.mkdir(parents=True, exist_ok=True)
    FROZEN_INSIGHTS.mkdir(parents=True, exist_ok=True)

    metas: List[Dict[str, Any]] = []
    for c in CASES:
        metas.append(build_case_meta(c))

    # ---------------- 步骤 1：补齐 on-demand 评论分析 ----------------
    log("步骤 1：构建素材包（触发缺失快照的评论分析）")
    packs = {}
    for m in metas:
        notes, notes_meta = load_notes(m["run_id"])
        m["notes_meta"] = notes_meta
        if not notes:
            log(f"  !! {m['case_id']}: NoteItems 为空 → 中止")
            return 2
        ammo_goal = compose_ammo_goal(
            research_subject=m["subject"],
            task_goal=m["task_goal"],
            content_angle=m["content_angle"],
        )
        try:
            ammo = build_writing_ammo(
                notes, audience=m["audience"], goal=ammo_goal, persist_snapshot=True
            )
        except Exception as e:
            log(f"  !! {m['case_id']}: ammo 构建失败 {type(e).__name__}: {e} → 中止")
            return 2
        packs[m["case_id"]] = ammo
        log(
            f"  {m['case_id']:26} notes={len(notes)} degraded={len(ammo.degraded)} "
            f"insights_chars={len(ammo.prompt_block or '')}"
        )

    # ---------------- 步骤 2：冻结素材包 + 一致性断言 ----------------
    log("步骤 2：冻结 frozen_insights 并做双构建一致性断言")
    results = []
    for m in metas:
        case_id = m["case_id"]
        notes, _ = load_notes(m["run_id"])
        ammo_goal = compose_ammo_goal(
            research_subject=m["subject"],
            task_goal=m["task_goal"],
            content_angle=m["content_angle"],
        )
        rebuilt = build_writing_ammo(
            notes, audience=m["audience"], goal=ammo_goal, persist_snapshot=True
        )
        first = packs[case_id].prompt_block or ""
        second = rebuilt.prompt_block or ""
        same = first == second
        out = FROZEN_INSIGHTS / f"{case_id}.txt"
        out.write_text(first, encoding="utf-8")
        m["frozen_insights_path"] = f"frozen/frozen_insights/{case_id}.txt"
        m["frozen_insights_sha256"] = sha_text(first)
        m["insights_deterministic"] = same
        results.append((case_id, same, len(first)))
        log(
            f"  {case_id:26} identical={same} chars={len(first)} "
            f"sha={sha_text(first)[:12]}"
        )

    failures = [c for c, ok, _ in results if not ok]
    if failures:
        log(f"!! 一致性断言失败：{failures} → 中止，不继续")
        return 3

    # 冻结 case 元信息（步骤 3/4 会补 strategy 与 effective_tone）
    for m in metas:
        p = FROZEN_CASES / f"{m['case_id']}.json"
        write_json(
            p,
            {
                "case_id": m["case_id"],
                "source": m["source"],
                "genre_slot": m["genre_slot"],
                "counts_for_core": m["counts_for_core"],
                "run_id": m["run_id"],
                "task_id": m["task_id"],
                "subject": m["subject"],
                "task_goal": m["task_goal"],
                "content_angle": m["content_angle"],
                "audience": m["audience"],
                "frozen_tone": m["tone"],
                "creator_experience": m["creator_experience"],
                "writing_constraints": m["writing_constraints"],
                "aligned_base": m["aligned_base"],
                "opportunity_snapshot": m["opportunity_snapshot"],
                "confirmed_topic": m["confirmed_topic"],
                "confirmed_reason": m["confirmed_reason"],
                "classification": m["classification"],
                "strategy_status": m["strategy_status"],
                "strategy_source": m["strategy_source"],
                "strategy": (
                    m["strategy"].model_dump(mode="json")
                    if m["strategy"] is not None
                    else None
                ),
                "strategy_constraint_block": m["strategy_constraint_block"],
                "notes_meta": m.get("notes_meta"),
                "frozen_insights_path": m["frozen_insights_path"],
                "frozen_insights_sha256": m["frozen_insights_sha256"],
                "insights_deterministic": m["insights_deterministic"],
                "effective_tone": None,
                "frozen_at": utc_now(),
            },
        )

    log(f"步骤 1-2 完成：8 案例素材包已冻结，一致性断言 8/8 PASS")
    log(f"新案例待步骤 3 冻结策略：{NEW_CASE_IDS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
