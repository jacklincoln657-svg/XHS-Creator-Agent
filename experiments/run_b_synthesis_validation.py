"""方案 B（单轮增量综合）真实 LLM 验证。

复用历史 Extraction 叶记录，**不重跑 Extraction**，只跑新版综合阶段。

用法（项目根执行）::

    .venv/Scripts/python.exe experiments/run_b_synthesis_validation.py

输出写入 `experiments/out/b_synthesis_validation/`，不覆盖任何历史数据。
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.services.research import insight_pipeline as ip  # noqa: E402
from app.services.research.insight_corpus import load_insight_corpus  # noqa: E402
from app.services.research.insight_induction import InducedRecord  # noqa: E402

# ── 固定输入（不得修改）──────────────────────────────────────────────────
INPUT_RESULT = ROOT / "experiments/out/real_llm_recovery/result.json"
#: 该 result.json 的叶记录来自这个 run 的语料（用于解析评论原文）。
CORPUS_RUN_ID = "07497440775948d7bfeea2760b1be3e6"

OUT_DIR = ROOT / "experiments/out/b_synthesis_validation"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class CountingLLM:
    """统计真实 LLM 调用次数与单次耗时（不改变任何行为）。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self.calls: List[Dict[str, Any]] = []

    def invoke(self, prompt: str):
        t0 = time.time()
        resp = self._inner.invoke(prompt)
        with self._lock:
            self.calls.append({"seconds": round(time.time() - t0, 1)})
        return resp


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    input_sha = sha256_file(INPUT_RESULT)
    raw = json.loads(INPUT_RESULT.read_text(encoding="utf-8"))
    leaf = [InducedRecord.from_dict(r) for r in raw["leaf_records"]]

    corpus = load_insight_corpus(CORPUS_RUN_ID)
    lookup = {(n.note_id, i): t for n in corpus.notes for i, t in n.indexed()}
    unresolved = [
        (n, i) for r in leaf for n, i in r.evidence if (n, i) not in lookup
    ]
    if unresolved:
        print(f"ABORT: {len(unresolved)} evidence keys cannot be resolved", flush=True)
        return 2

    prompt_path = ROOT / "app/prompts" / ip.SYNTHESIS_PROMPT_FILE
    prompt_sha = sha256_file(prompt_path)

    print(f"input     : {INPUT_RESULT}", flush=True)
    print(f"input sha : {input_sha}", flush=True)
    print(f"leaf      : {len(leaf)}", flush=True)
    print(f"corpus    : notes={len(corpus.notes)} comments={corpus.total_comments}", flush=True)
    print(f"prompt sha: {prompt_sha}", flush=True)
    print(f"model     : {settings.openai_model} temp={ip.TEMPERATURE}", flush=True)

    counter = CountingLLM(ip._default_llm_factory())

    t0 = time.time()
    synthesis, metrics = ip.synthesize_insights(
        leaf,
        lookup,
        llm_factory=lambda: counter,
    )
    elapsed = round(time.time() - t0, 1)

    total = len(leaf) + len(synthesis)
    summary: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": ip.TEMPERATURE,
        "prompt_version": ip.PROMPT_VERSION,
        "prompt_file": str(prompt_path.relative_to(ROOT)),
        "prompt_sha256": prompt_sha,
        "input_file": str(INPUT_RESULT.relative_to(ROOT)),
        "input_sha256": input_sha,
        "corpus_run_id": CORPUS_RUN_ID,
        "corpus_notes": len(corpus.notes),
        "corpus_comments": corpus.total_comments,
        "leaf_records": len(leaf),
        "llm_calls": len(counter.calls),
        "call_seconds": [c["seconds"] for c in counter.calls],
        "synthesis_batches": metrics["batches"],
        "batches_ok": metrics["batches"] - metrics["failed_batches"],
        "failed_batches": metrics["failed_batches"],
        "batches_without_output": metrics["batches_without_output"],
        "synthesis_records": len(synthesis),
        "final_records": total,
        "evidence_overlap_flags": metrics["evidence_overlap_flags"],
        "avg_evidence_per_synthesis": metrics["avg_evidence_per_synthesis"],
        "synthesis_seconds": metrics["seconds"],
        "total_seconds": elapsed,
        "batch_log": metrics["batch_log"],
    }

    payload = {
        "schema_version": 2,
        "run_id": "b_synthesis_validation",
        "summary": summary,
        "records": [r.to_dict() for r in leaf + synthesis],
    }
    target = OUT_DIR / "result.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== summary ===", flush=True)
    for k, v in summary.items():
        if k in ("call_seconds", "batch_log"):
            continue
        print(f"  {k}: {v}", flush=True)
    print(f"\nsaved: {target}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
