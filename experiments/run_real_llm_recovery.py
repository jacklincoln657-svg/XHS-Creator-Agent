"""真实 LLM 冒烟：验证归纳链的失败恢复（二分 / 预算 / 局部失败继续）。

用法（PowerShell）：
    $env:PYTHONUTF8='1'
    .\\.venv\\Scripts\\python.exe experiments\\run_real_llm_recovery.py 07497440775948d7bfeea2760b1be3e6

只读语料，不写生产数据；输出落在 `experiments/out/real_llm_recovery/`。
切片缓存写入磁盘，中断后重跑可复用已成功切片，避免重复付费。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.research.insight_corpus import load_insight_corpus  # noqa: E402
from app.services.research.insight_induction import InducedRecord  # noqa: E402
from app.services.research.insight_pipeline import run_induction  # noqa: E402

OUT = ROOT / "experiments" / "out" / "real_llm_recovery"
CACHE_FILE = OUT / "slice_cache.json"


def make_cache():
    OUT.mkdir(parents=True, exist_ok=True)
    store = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.is_file() else {}

    def cache_get(key):
        rows = store.get(key)
        if rows is None:
            return None
        return [InducedRecord(**r) for r in rows]

    def cache_put(key, records):
        store[key] = [r.to_dict() for r in records]
        CACHE_FILE.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")

    return cache_get, cache_put, len(store)


def main() -> int:
    run_id = sys.argv[1] if len(sys.argv) > 1 else "07497440775948d7bfeea2760b1be3e6"
    concurrency = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    corpus = load_insight_corpus(run_id)
    cache_get, cache_put, cached = make_cache()
    print(f"corpus: notes={len(corpus.notes)} comments={corpus.total_comments}", flush=True)
    print(f"cache: {cached} slices already stored", flush=True)

    t0 = time.time()
    result = run_induction(
        corpus,
        concurrency=concurrency,
        cache_get=cache_get,
        cache_put=cache_put,
    )
    elapsed = time.time() - t0

    payload = result.to_dict()
    payload["_elapsed_sec"] = round(elapsed, 1)
    target = OUT / "result.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== summary ===", flush=True)
    for k, v in result.summary.items():
        print(f"  {k}: {v}", flush=True)
    print(f"  isolated_slices: {len(result.isolated)}", flush=True)
    print(f"  elapsed: {elapsed:.1f}s", flush=True)

    print("\n=== layers ===", flush=True)
    for m in result.layers:
        slices = m.get("slices") or []
        print(
            "  L%s inputs=%s outputs=%s sec=%s isolated=%s inputs_isolated=%s "
            "budget_exhausted=%s complete=%s bisects=%s attempts=%s"
            % (
                m.get("layer"),
                m.get("inputs"),
                m.get("outputs"),
                m.get("seconds"),
                m.get("isolated_slices"),
                m.get("isolated_inputs"),
                m.get("budget_exhausted"),
                m.get("complete"),
                sum(s.get("bisects", 0) for s in slices),
                sum(s.get("attempts", 0) for s in slices),
            ),
            flush=True,
        )
        for s in slices:
            if s.get("status") != "ok":
                print(
                    "    slice %s inputs=%s status=%s bisects=%s attempts=%s err=%s"
                    % (
                        s.get("slice"),
                        s.get("inputs"),
                        s.get("status"),
                        s.get("bisects"),
                        s.get("attempts"),
                        (s.get("error") or "")[:160],
                    ),
                    flush=True,
                )

    print(f"\nresult -> {target}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
