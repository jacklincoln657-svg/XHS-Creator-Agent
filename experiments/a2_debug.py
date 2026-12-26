"""A2 单步复现与诊断：复用已落盘的 A1 画像，只重跑 A2 并把结果存盘。

## 为什么要它

A2 是长输出调用，失败时如果只留下一行 `JSON 解析失败`，
就无法判断是截断、未转义引号还是模型真的写坏了 JSON。
本脚本走生产的 `run_a2`（**两路并行**），打印每一路的耗时与结束原因，
并把完整结果写到 `a2_debug.json`。

## 用法

    python experiments/a2_debug.py <run_id>

读取 `data/raw/research_runs/{run_id}/a_layer.json` 的 A1 画像（**不重跑 A1**），
结果写入同目录的 `a2_debug.json`。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.services.research.insight_a_layer_store import load_a_layer  # noqa: E402
from app.services.research.insight_a_stages import (  # noqa: E402
    A2ValidationError,
    run_a2,
)
from app.services.research.insight_pipeline import _load_prompt  # noqa: E402
from app.services.research.insight_research_service import (  # noqa: E402
    _request_of,
    _stage_llm_factory,
)
from app.services.research.insight_a_stages import PROMPT_A2  # noqa: E402

RUNS_DIR = ROOT / "data" / "raw" / "research_runs"


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python experiments/a2_debug.py <run_id>", file=sys.stderr)
        return 2
    run_id = sys.argv[1]
    out_dir = RUNS_DIR / run_id

    payload = load_a_layer(run_id)
    profiles = (payload.get("a1") or {}).get("profiles") or []
    if not profiles:
        print("a_layer.json 里没有 A1 画像，先跑 A 层", file=sys.stderr)
        return 2
    print(f"A1 画像: {len(profiles)} 篇（不重跑 A1）")

    brief = _request_of(run_id).get("research_brief") or {}
    prompts = {PROMPT_A2: _load_prompt(PROMPT_A2)}
    max_tokens = int(getattr(settings, "insight_a2_max_output_tokens", 64000) or 64000)

    def checkpoint(event: dict) -> None:
        if event.get("stage") != "a2":
            return
        keys = ("unit", "event", "finish_reason", "seconds", "fields", "error")
        print("  " + " ".join(f"{k}={event[k]}" for k in keys if k in event))

    try:
        result = run_a2(
            profiles,
            brief,
            prompts=prompts,
            llm_factory=_stage_llm_factory(),
            max_output_tokens=max_tokens,
            checkpoint=checkpoint,
        )
    except A2ValidationError as exc:
        print(f"\n=== A2 失败：{exc}")
        for v in exc.violations:
            print(f"  - {v}")
        return 1

    (out_dir / "a2_debug.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for part, finish in (result.get("finish_reasons") or {}).items():
        print(f"{part}: finish_reason={finish!r}")
    print(f"topics={len(result.get('topics') or [])}")
    print(f"结果已存: {out_dir / 'a2_debug.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
