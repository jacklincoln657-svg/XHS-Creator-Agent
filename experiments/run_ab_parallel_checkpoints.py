"""A/B 两层并行实测：跑一次并行，记录各自耗时、产出与重试。

## 用途

验证 `insight_research_service.run_insight_research` 里 7b/7c 的并行：
两层同时启动，总耗时约等于较慢的那一层，且一层失败不影响另一层。

本脚本**复用生产函数**（`_run_a_layer` / `_run_b_layer`），不重写流程，
只负责计时、落检查点、汇总。事件写进：

    data/raw/research_runs/{run_id}/ab_parallel_checkpoints.jsonl

## 用法

    python experiments/run_ab_parallel_checkpoints.py <run_id> [--only a|b]

`--only` 用于单独重跑一层做对照（默认两层并行）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.services.research.insight_research_service import (  # noqa: E402
    _run_a_layer,
    _run_b_layer,
)

RUNS_DIR = ROOT / "data" / "raw" / "research_runs"


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    only = ""
    for arg in sys.argv[1:]:
        if arg.startswith("--only"):
            only = arg.split("=", 1)[1] if "=" in arg else ""
    if not args:
        print("用法: python experiments/run_ab_parallel_checkpoints.py <run_id> [--only=a|b]",
              file=sys.stderr)
        return 2
    run_id = args[0]
    out_dir = RUNS_DIR / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = out_dir / "ab_parallel_checkpoints.jsonl"
    checkpoint_path.write_text("", encoding="utf-8")

    def write_event(layer: str, ev: Dict[str, Any]) -> None:
        payload = {"layer": layer, "elapsed": round(time.time() - t0, 1), **ev}
        with checkpoint_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        stage = ev.get("stage", "?")
        event = ev.get("event", "?")
        unit = ev.get("unit", "")
        extra = " ".join(
            f"{k}={ev[k]}"
            for k in ("index", "total", "seconds", "finish_reason", "error")
            if ev.get(k) not in (None, "")
        )
        print(f"[{payload['elapsed']:>7.1f}s] {layer} {stage} {unit} {event} {extra}",
              flush=True)

    timing: Dict[str, float] = {}

    async def run_b() -> Dict[str, Any]:
        started = time.time()
        b_concurrency = int(getattr(settings, "insight_b_concurrency", 4) or 4)
        try:
            summary = await asyncio.to_thread(
                _run_b_layer,
                run_id,
                lambda ev: write_event("b", ev),
                b_concurrency,
            )
        except Exception as exc:  # noqa: BLE001 - 如实记录
            summary = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        timing["b"] = round(time.time() - started, 1)
        return summary

    async def run_a() -> Dict[str, Any]:
        started = time.time()
        try:
            summary = await asyncio.to_thread(
                _run_a_layer,
                run_id,
                lambda ev: write_event("a", ev),
                int(getattr(settings, "insight_a_concurrency", 4) or 4),
            )
        except Exception as exc:  # noqa: BLE001
            summary = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        timing["a"] = round(time.time() - started, 1)
        return summary

    async def main_async() -> Dict[str, Any]:
        if only == "a":
            return {"a": await run_a()}
        if only == "b":
            return {"b": await run_b()}
        a, b = await asyncio.gather(run_a(), run_b())
        return {"a": a, "b": b}

    t0 = time.time()
    print(f"run_id={run_id} only={only or '（两层并行）'}", flush=True)
    print(f"检查点文件: {checkpoint_path}", flush=True)
    results = asyncio.run(main_async())
    total = round(time.time() - t0, 1)

    print(f"\n=== 墙钟 {total}s ===", flush=True)
    print(f"各层耗时: {timing}", flush=True)
    if timing:
        print(f"串行等效（各层之和）: {round(sum(timing.values()), 1)}s", flush=True)
        print(f"并行节省: {round(sum(timing.values()) - total, 1)}s", flush=True)
    for layer, summary in results.items():
        short = {
            k: summary.get(k)
            for k in ("ok", "error", "corpus_notes", "topics", "records", "insights",
                      "conclusions", "a2_error", "retries")
            if k in summary
        }
        print(f"{layer}: {json.dumps(short, ensure_ascii=False)}", flush=True)

    ok = all(bool(s.get("ok")) for s in results.values())
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
