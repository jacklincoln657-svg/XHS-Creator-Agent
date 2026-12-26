"""并发小规模验证：串行基准 vs 并发 4。

⚠️ 并发不改变输入，但 LLM 输出本身有波动，因此**不比较输出是否逐字相同**，
而是比较：合规率、证据映射是否通过校验、输出条数、实际耗时。

不跑全量，只取 2 层各 4 个切片。
"""
from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.insight_corpus import load_insight_corpus  # noqa: E402
from app.services.research.insight_induction import (  # noqa: E402
    InducedRecord,
    check_evidence_grounded,
    check_mapping_closure,
)

OUT = ROOT / "out" / "full_corpus"
RUN_ID = "07497440775948d7bfeea2760b1be3e6"


def _load(path: Path) -> list[InducedRecord]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(rows, dict):
        rows = rows["outputs"]
    return [
        InducedRecord(
            observation=r["observation"],
            evidence=[(e["note_id"], e["index"]) for e in r["evidence"]],
            label=r.get("label", ""),
            relation=r.get("relation", "merged"),
            distinction=r.get("distinction", ""),
            merged_from=r.get("merged_from") or [],
        )
        for r in rows
    ]


def main() -> int:
    from run_full_corpus_induction import induce_layer

    corpus = load_insight_corpus(RUN_ID)
    lookup = {(n.note_id, i): t for n in corpus.notes for i, t in n.indexed()}
    l1 = _load(OUT / "layer_1.json")
    l3 = _load(OUT / "layer_3.json")
    jobs = [(1, l1[i * 60 : (i + 1) * 60]) for i in range(2)]
    jobs += [(3, l3[i * 60 : (i + 1) * 60]) for i in range(2)]

    def run(job):
        layer, sl = job
        t0 = time.time()
        try:
            outs = induce_layer(sl, lookup, layer, use_cache=False)
            check_mapping_closure(outs, len(sl))
            check_evidence_grounded(outs, [r.evidence for r in sl])
            ok = True
            err = ""
        except Exception as exc:  # noqa: BLE001
            outs, ok, err = [], False, str(exc)[:80]
        return {
            "layer": layer,
            "inputs": len(sl),
            "outputs": len(outs),
            "compliant": ok,
            "error": err,
            "seconds": round(time.time() - t0, 1),
            "evidence": len({k for o in outs for k in o.evidence}),
        }

    print("== serial ==")
    t0 = time.time()
    serial = [run(j) for j in jobs]
    serial_s = round(time.time() - t0, 1)
    for r in serial:
        print(r)

    print("== concurrent 4 ==")
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=4) as pool:
        conc = list(pool.map(run, jobs))
    conc_s = round(time.time() - t0, 1)
    for r in conc:
        print(r)

    print()
    print(f"serial {serial_s}s -> concurrent4 {conc_s}s "
          f"(speedup {round(serial_s / conc_s, 2)}x)")
    print(f"compliant serial {sum(r['compliant'] for r in serial)}/{len(serial)} "
          f"concurrent {sum(r['compliant'] for r in conc)}/{len(conc)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
