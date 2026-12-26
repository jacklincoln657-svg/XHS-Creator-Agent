"""阶段一真实验证：生产入口 `_run_b_layer` + 磁盘缓存命中。

只跑最小的真实 run，不做全量。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.research.insight_research_service import _run_b_layer  # noqa: E402


def main() -> int:
    run_id = sys.argv[1]
    t0 = time.time()
    first = _run_b_layer(run_id)
    t1 = time.time()
    print("first :", json.dumps(first, ensure_ascii=False), flush=True)
    print(f"first elapsed: {t1 - t0:.1f}s", flush=True)

    second = _run_b_layer(run_id)
    t2 = time.time()
    print("second:", json.dumps(second, ensure_ascii=False), flush=True)
    print(f"second elapsed: {t2 - t1:.1f}s", flush=True)

    ok = (
        first.get("ok")
        and second.get("ok")
        and second.get("cached_slices", 0) >= first.get("cached_slices", 0)
    )
    print("VERDICT:", "ok" if ok else "check", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
