"""针对性验证：先用已知失败切片调参，再用未参与的切片确认。不重新提取。

已知失败切片（由步骤 6 全量实验记录）：
- L1 slice 5：输入 = leaf[300:360]
- L4 slice 2：输入 = layer_3 outputs[120:180]
- L4 slice 3：输入 = layer_3 outputs[180:240]
- L6 slice 0：输入 = layer_5 outputs[0:60]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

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
    leaf = _load(OUT / "leaf_records.json")
    l3 = _load(OUT / "layer_3.json")
    l5 = _load(OUT / "layer_5.json")

    cases = [
        ("KNOWN L1s5", 1, leaf[300:360]),
        ("KNOWN L4s2", 4, l3[120:180]),
        ("KNOWN L4s3", 4, l3[180:240]),
        ("KNOWN L6s0", 6, l5[0:60]),
        ("UNSEEN L1s0", 1, leaf[0:60]),
        ("UNSEEN L2s3", 2, _load(OUT / "layer_1.json")[180:240]),
    ]
    ok = 0
    for name, layer, sl in cases:
        attempts = 0
        err = ""
        for attempt in range(1, 4):
            attempts = attempt
            try:
                outs = induce_layer(sl, lookup, layer)
                check_mapping_closure(outs, len(sl))
                check_evidence_grounded(outs, [r.evidence for r in sl])
                err = ""
                break
            except Exception as exc:  # noqa: BLE001
                err = str(exc)[:110]
                print(f"  {name} attempt {attempt}: {err}")
        status = "PASS" if not err else "FAIL"
        ok += status == "PASS"
        print(f"{name}: {status} attempts={attempts} {len(sl)} -> {len(outs) if not err else 0}")
    print(f"passed {ok}/{len(cases)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
