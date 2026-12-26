# -*- coding: utf-8 -*-
"""阶段 A1 断言核验：A-1 .. A-7（读取证据，不做新调用）。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

EVID = Path("data/debug/creation_chain_stage_a/A1_verification_evidence")


def sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def main() -> int:
    task = json.loads((EVID / "task_after.json").read_text(encoding="utf-8"))
    snap = json.loads(
        (EVID / "writer_run" / "02b_expression_strategy.json").read_text(encoding="utf-8")
    )["data"]
    meta = json.loads(
        (EVID / "writer_run" / "04_writer_prompt.json").read_text(encoding="utf-8")
    )
    prompt_text = (EVID / "writer_run" / "04_writer_prompt.txt").read_text(encoding="utf-8")
    result = json.loads(
        (EVID / "writer_run" / "03_agent_generated.json").read_text(encoding="utf-8")
    )["data"]

    runs = task.get("writer_runs") or []
    summary = runs[-1] if runs else {}
    writer_run_id = str(summary.get("writer_run_id") or "")
    run_dir = Path("data/debug/runs") / writer_run_id

    # 成稿
    results = result.get("results") or []
    contents = (results[0] or {}).get("contents") or []
    c0 = contents[0] if contents else {}
    content_type = str(c0.get("content_type") or "")
    body = str(c0.get("body") or "")
    title = str(c0.get("title") or "")

    traces = snap.get("content_request_traces") or []
    t0 = traces[0] if traces else {}
    input_topic = str((snap.get("input_snapshot") or {}).get("topic") or "")

    A = {}

    # A-1 Task 有本次 writer_run 条目且字段完整
    need = [
        "writer_run_id",
        "research_run_id",
        "strategy_status",
        "strategy_genre",
        "strategy_block_sha256",
        "writer_prompt_sha256",
        "prompt_template_sha256",
        "content_type",
        "artifacts",
    ]
    A["A-1"] = {
        "pass": bool(summary) and all(summary.get(k) not in (None, "") for k in need),
        "detail": {
            "writer_runs_len": len(runs),
            "missing_fields": [k for k in need if not summary.get(k)],
            "writer_run_id": writer_run_id,
        },
    }

    # A-2 策略快照完整
    need2 = ["strategy", "status", "errors", "attempts", "elapsed_ms"]
    A["A-2"] = {
        "pass": all(k in snap for k in need2),
        "detail": {
            "status": snap.get("status"),
            "attempts": snap.get("attempts"),
            "elapsed_ms": snap.get("elapsed_ms"),
            "errors": snap.get("errors"),
            "degraded_reason": snap.get("degraded_reason"),
            "strategy_genre": (snap.get("strategy") or {}).get("genre"),
            "strategy_stance": (snap.get("strategy") or {}).get("stance"),
            "first_person_policy": (snap.get("strategy") or {}).get("first_person_policy"),
            "missing": [k for k in need2 if k not in snap],
        },
    }

    # A-3 策略块逐字出现在实际 Prompt 且 SHA 一致
    block = str(snap.get("constraint_block") or "")
    block_in_prompt = block in prompt_text
    sha_ok = (
        sha(block) == snap.get("strategy_block_sha256")
        and meta.get("strategy_block_sha256") == snap.get("strategy_block_sha256")
        and sha(prompt_text) == meta.get("writer_prompt_sha256")
    )
    A["A-3"] = {
        "pass": bool(block) and block_in_prompt and sha_ok,
        "detail": {
            "strategy_block_in_prompt": block_in_prompt,
            "meta_flag": meta.get("strategy_block_in_prompt"),
            "block_sha_match": sha(block) == snap.get("strategy_block_sha256"),
            "meta_block_sha_match": meta.get("strategy_block_sha256")
            == snap.get("strategy_block_sha256"),
            "prompt_sha_match": sha(prompt_text) == meta.get("writer_prompt_sha256"),
            "prompt_chars": len(prompt_text),
        },
    }

    # A-4 成稿 content_type 与策略 genre 对齐
    genre = str((snap.get("strategy") or {}).get("genre") or "")
    A["A-4"] = {
        "pass": bool(content_type) and content_type == genre,
        "detail": {
            "strategy_genre": genre,
            "content_type": content_type,
            "title": title,
            "body_chars": len(body),
        },
    }

    # A-5 策略输入属于本次 writer_run
    trace_topic = str(t0.get("topic") or "")
    topic_match = bool(input_topic) and input_topic == trace_topic
    ids = {
        "task_id": {
            "snap": snap.get("task_id"),
            "meta": meta.get("task_id"),
            "task": task.get("task_id"),
        },
        "writer_run_id": {
            "snap": snap.get("writer_run_id"),
            "meta": meta.get("writer_run_id"),
            "task_summary": summary.get("writer_run_id"),
            "run_dir": writer_run_id,
        },
        "research_run_id": {
            "snap": snap.get("research_run_id"),
            "meta": meta.get("research_run_id"),
            "task_run_id": task.get("run_id"),
            "task_summary": summary.get("research_run_id"),
        },
    }
    ids_ok = (
        ids["task_id"]["snap"] == ids["task_id"]["task"]
        and ids["task_id"]["snap"] == ids["task_id"]["meta"]
        and ids["writer_run_id"]["snap"] == writer_run_id == ids["writer_run_id"]["meta"]
        and ids["research_run_id"]["snap"] == ids["research_run_id"]["task_run_id"]
        and ids["research_run_id"]["snap"] == ids["research_run_id"]["meta"]
    )
    A["A-5"] = {
        "pass": bool(topic_match and ids_ok),
        "detail": {
            "input_snapshot_topic": input_topic,
            "content_request_trace_topic": trace_topic,
            "topic_match": topic_match,
            "ids": ids,
            "ids_ok": ids_ok,
        },
    }

    # A-6 产物位于可定位的 writer_run 目录
    files = [
        "02b_expression_strategy.json",
        "03_agent_generated.json",
        "04_writer_prompt.txt",
        "04_writer_prompt.json",
    ]
    present = {f: (run_dir / f).is_file() for f in files}
    A["A-6"] = {
        "pass": all(present.values()) and run_dir.is_dir(),
        "detail": {"run_dir": str(run_dir), "present": present},
    }

    # A-7 策略状态 ok
    A["A-7"] = {
        "pass": snap.get("status") == "ok",
        "detail": {
            "status": snap.get("status"),
            "degraded_reason": snap.get("degraded_reason"),
            "errors": snap.get("errors"),
        },
    }

    out = {
        "task_id": task.get("task_id"),
        "source_task_id": "dt_c757b6b7bfc3417a90fb3c85",
        "writer_run_id": writer_run_id,
        "research_run_id": task.get("run_id"),
        "topic_count": 1,
        "assertions": A,
        "all_pass": all(v["pass"] for v in A.values()),
    }
    (EVID / "assertions.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for k, v in A.items():
        print(f"{k}: {'PASS' if v['pass'] else 'FAIL'}")
    print("ALL:", "PASSED" if out["all_pass"] else "NOT_PASSED")
    return 0 if out["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
