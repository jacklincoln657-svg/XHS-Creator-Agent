"""单轮 A 层运行：跑一次 `_run_a_layer`，实时打印检查点并落盘。

## 用途

- **看进度**：A1 每篇的开始与结束、A2 的开始与结束都会打一行，
  长任务不再只能靠猜是否卡住。
- **查问题**：失败时记下出错单元、异常类型与耗时；全部事件同时写进

      data/raw/research_runs/{run_id}/a_layer_checkpoints.jsonl

  每行一个 JSON 事件，可事后逐条对照「在哪一步出的问题」。

用法：

    python experiments/run_a_layer_checkpoints.py <run_id> [concurrency]

结果由 `_run_a_layer` 落盘到 `data/raw/research_runs/{run_id}/a_layer.json`。
"""

from __future__ import annotations

import json
import logging
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.research.insight_research_service import _run_a_layer  # noqa: E402

# 阶段进度必须能实时看到，否则长任务只能靠猜是否卡住。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
    force=True,
)

RUNS_DIR = ROOT / "data" / "raw" / "research_runs"

#: 打印时关心的字段。`index/total` 单独处理成 `[i/n]`。
_DETAIL_KEYS = (
    "comments",
    "topics",
    "problems",
    "profiles",
    "max_output_tokens",
    "finish_reason",
    "seconds",
    "error",
)


def _format_event(ev: Dict[str, Any]) -> str:
    """把检查点事件压成一行人类可读的进度。"""
    stage = ev.get("stage", "?")
    event = ev.get("event", "?")
    unit = ev.get("unit", "")
    index, total = ev.get("index"), ev.get("total")
    where = f"[{index}/{total}]" if index is not None and total else ""
    detail = " ".join(
        f"{k}={ev[k]}" for k in _DETAIL_KEYS if ev.get(k) not in (None, "", 0, "0")
    )
    return f"{stage} {where} {unit} {event} {detail}".rstrip()


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python experiments/run_a_layer_checkpoints.py <run_id> [concurrency]", file=sys.stderr)
        return 2
    run_id = sys.argv[1]
    concurrency = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    out_dir = RUNS_DIR / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = out_dir / "a_layer_checkpoints.jsonl"

    counts: Dict[str, int] = {}
    errors: List[Dict[str, Any]] = []

    def write_event(ev: Dict[str, Any]) -> None:
        # 立即 flush：进程被杀时也已落盘的最后一行就是卡住的位置。
        with checkpoint_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        print(_format_event(ev), flush=True)
        key = f"{ev.get('stage')}:{ev.get('event')}"
        counts[key] = counts.get(key, 0) + 1
        if ev.get("event") == "error":
            errors.append(ev)

    checkpoint_path.write_text("", encoding="utf-8")  # 本次运行重新开始记录
    print(f"检查点文件: {checkpoint_path}", flush=True)

    t0 = time.time()
    try:
        summary = _run_a_layer(run_id, checkpoint=write_event, concurrency=concurrency)
    except Exception as exc:  # noqa: BLE001 - 失败必须留下完整痕迹
        elapsed = time.time() - t0
        print(f"\n=== 失败（{elapsed:.1f}s）===", flush=True)
        print(f"{type(exc).__name__}: {exc}", flush=True)
        for ev in errors[-3:]:
            print(f"最后出错单元: {_format_event(ev)}", flush=True)
        print(f"事件统计: {counts}", flush=True)
        print(f"检查点全文: {checkpoint_path}", flush=True)
        traceback.print_exc()
        return 1

    elapsed = time.time() - t0
    print(f"\n=== 完成（{elapsed:.1f}s）===", flush=True)
    print("summary:", json.dumps(summary, ensure_ascii=False), flush=True)
    print(f"事件统计: {counts}", flush=True)
    print(f"检查点全文: {checkpoint_path}", flush=True)
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
