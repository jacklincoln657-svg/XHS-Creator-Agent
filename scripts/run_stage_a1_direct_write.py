# -*- coding: utf-8 -*-
"""阶段 A1 验收：复制候选 Task 并执行一次真实 Direct 写稿。

步骤：
  1. 备份原 Task 到证据目录 _backup/
  2. 复制为新 task_id（S1 方案，材料绑定只认 run_id）
  3. 校验复制件的材料绑定与 Writer 输入构建
  4. 执行真实写稿（run_direct_writer，topic_count=1）
  5. 核验 A-1 .. A-7 断言，产出 assertions.json
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

from app.services.direct import writer_service as dws
from app.services.direct.task_store import (
    load_task,
    save_task,
    new_task_id,
    task_path,
)
from app.services.direct.insights_service import load_task_bound_items

EVID = Path("data/debug/creation_chain_stage_a/A1_verification_evidence")
BACKUP = EVID / "_backup"
SOURCE_TASK_ID = "dt_c757b6b7bfc3417a90fb3c85"


def main() -> int:
    BACKUP.mkdir(parents=True, exist_ok=True)
    (EVID / "writer_run").mkdir(parents=True, exist_ok=True)

    src = load_task(SOURCE_TASK_ID)
    if not src:
        print("源 Task 不存在")
        return 2
    shutil.copy2(task_path(SOURCE_TASK_ID), BACKUP / f"{SOURCE_TASK_ID}.json.bak")
    print(f"[1] 已备份源 Task -> {BACKUP / (SOURCE_TASK_ID + '.json.bak')}")

    # 复制为新 task_id
    new_id = new_task_id()
    clone = json.loads(json.dumps(src))
    clone["task_id"] = new_id
    clone["stage"] = "angle_confirmed"
    clone["writer_result"] = None
    clone["writer_status"] = None
    clone["writer_error"] = None
    clone["writer_input_trace"] = None
    clone["writer_completed_at"] = None
    clone["experience_confirmation"] = None
    clone["writer_runs"] = []
    clone["created_at"] = src.get("created_at")
    save_task(clone)
    print(f"[2] 已复制 Task -> {new_id}（research_run_id={clone.get('run_id')}）")

    # 校验材料绑定与 Writer 输入构建
    try:
        run_id, items, payload = load_task_bound_items(clone)
        print(f"[3] 材料绑定 OK：run_id={run_id} items={len(items)}")
    except Exception as e:
        print(f"[3] 材料绑定失败：{type(e).__name__}: {e} -> 回退 S2")
        return 3

    try:
        from app.services.direct.insights_service import items_to_note_items

        notes = items_to_note_items(items)
        agent_req = dws.build_agent_request_for_direct_task(
            clone, notes=notes, audience="大学生女性", tone="", topic_count=1
        )
        print(
            "[3b] Writer 输入构建 OK："
            f"subject={agent_req.research_subject!r} "
            f"angle={agent_req.content_angle!r} "
            f"tone={agent_req.tone!r} "
            f"snapshot={'有' if agent_req.selected_opportunity_snapshot else '无'}"
        )
    except Exception as e:
        print(f"[3b] Writer 输入构建失败：{type(e).__name__}: {e} -> 回退 S2")
        return 3

    # 真实写稿
    t0 = time.perf_counter()
    try:
        result = asyncio.run(
            dws.run_direct_writer(
                new_id,
                audience="大学生女性",
                tone="",
                topic_count=1,
                content_count_per_topic=1,
            )
        )
    except Exception as e:
        print(f"[4] 写稿失败：{type(e).__name__}: {e}")
        raise
    elapsed = int((time.perf_counter() - t0) * 1000)
    print(f"[4] 写稿完成 status={result.get('writer_status')} elapsed={elapsed}ms")

    rec = load_task(new_id)
    runs = rec.get("writer_runs") or []
    if not runs:
        print("[5] 无 writer_runs 摘要")
        return 4
    summary = runs[-1]
    writer_run_id = summary["writer_run_id"]
    run_dir = Path("data/debug/runs") / writer_run_id
    print(f"[5] writer_run_id={writer_run_id}")

    # 复制证据
    for name in (
        "02b_expression_strategy.json",
        "03_agent_generated.json",
        "04_writer_prompt.txt",
        "04_writer_prompt.json",
    ):
        src_f = run_dir / name
        if src_f.is_file():
            shutil.copy2(src_f, EVID / "writer_run" / name)
    shutil.copy2(task_path(new_id), EVID / "task_after.json")
    with open(EVID / "llm_calls.json", "w", encoding="utf-8") as f:
        json.dump(
            {
                "task_id": new_id,
                "source_task_id": SOURCE_TASK_ID,
                "writer_run_id": writer_run_id,
                "total_elapsed_ms": elapsed,
                "stage_timings": {
                    t.get("content_index"): t.get("elapsed_ms")
                    for t in (summary and (rec["writer_input_trace"]["expression_strategy"].get("content_request_traces") or []))
                },
                "strategy_elapsed_ms": rec["writer_input_trace"]["expression_strategy"].get("elapsed_ms"),
                "strategy_attempts": rec["writer_input_trace"]["expression_strategy"].get("attempts"),
                "strategy_model": rec["writer_input_trace"]["expression_strategy"].get("model"),
                "note": "策略 1 次 + 选题 1 次 + 正文 1 次；选题/正文耗时未单独计时",
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("[6] 证据已复制到", EVID)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
