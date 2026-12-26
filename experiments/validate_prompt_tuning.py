"""小切片验证：提示词微调后，观点是否更易辨认。不跑全量。

用 1 个切片对比「合并后的 observation 长度」与「条目数」，并打印结果供人工判读。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.insight_corpus import load_insight_corpus  # noqa: E402
from app.services.research.insight_induction import InducedRecord  # noqa: E402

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
    sl = _load(OUT / "layer_5.json")[0:60]
    outs = induce_layer(sl, lookup, 6, use_cache=False)
    lens = [len(o.observation) for o in outs]
    print(f"inputs {len(sl)} -> outputs {len(outs)}")
    print(f"obs length: max {max(lens)} avg {sum(lens)//len(lens)}")
    print(f"support>5: {sum(1 for o in outs if o.support_count > 5)}")
    for o in outs:
        if o.support_count >= 3:
            print(f"\n[{o.support_count}] {o.label}\n  {o.observation[:220]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
