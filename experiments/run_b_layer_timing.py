"""单轮 B 层计时：只跑一次 `_run_b_layer`，打印综合阶段耗时明细。

> ⚠️ 本脚本仍在读 v1 的 `layers` 明细。v2 落盘已不再写该字段，
> 因此这里只会打印空的分层段落，耗时请看 `summary` 里的
> `synthesis_seconds` / `total_seconds`。

用途：定位耗时大头（提取 vs 综合、批次秒数、重试次数）。
结果同时落盘到 `data/raw/research_runs/{run_id}/b_layer.json`。
"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.research.insight_b_layer_store import load_b_layer  # noqa: E402
from app.services.research.insight_research_service import _run_b_layer  # noqa: E402

# 阶段进度必须能实时看到，否则长任务只能靠猜是否卡住。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
    force=True,
)


def main() -> int:
    run_id = sys.argv[1]
    t0 = time.time()
    summary = _run_b_layer(run_id)
    elapsed = time.time() - t0

    print("summary:", json.dumps(summary, ensure_ascii=False), flush=True)
    print(f"elapsed: {elapsed:.1f}s", flush=True)

    payload = load_b_layer(run_id)
    total = float(payload["summary"].get("total_seconds") or 0)
    # v1 文件才有 layers；v2 已改为 summary 内的综合指标。
    layers = payload.get("layers") or []

    print("\n=== layers (仅 v1 文件) ===", flush=True)
    for m in layers:
        print(
            f"L{m.get('layer')}: in={m.get('inputs')} out={m.get('outputs')} "
            f"sec={m.get('seconds')} slices={len(m.get('slices') or [])} "
            f"attempts={sum(int(s.get('attempts') or 0) for s in (m.get('slices') or []))} "
            f"bisects={sum(int(s.get('bisects') or 0) for s in (m.get('slices') or []))} "
            f"cache_hits={sum(1 for s in (m.get('slices') or []) if s.get('cache_hit'))} "
            f"budget_exhausted={m.get('budget_exhausted')} "
            f"isolated={m.get('isolated_slices')}",
            flush=True,
        )

    print("\n=== breakdown ===", flush=True)
    print(f"total     : {total:.1f}s", flush=True)
    synth = float(payload["summary"].get("synthesis_seconds") or 0)
    if total and synth:
        print(f"synthesis : {synth:.1f}s ({synth / total * 100:.0f}%)", flush=True)
        print(f"extract   : {total - synth:.1f}s ({(total - synth) / total * 100:.0f}%)", flush=True)
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
