"""估算阶段 1（同篇整理）单次调用的输入规模。只读。"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
B_LAYER = (
    ROOT / "data" / "raw" / "research_runs" / "07497440775948d7bfeea2760b1be3e6" / "b_layer.json"
)


def main() -> None:
    records = json.loads(B_LAYER.read_text(encoding="utf-8"))["records"]
    per_note: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        note = r["evidence"][0]["note_id"]
        per_note[note].append(r)

    print(f"{'笔记':<10}{'记录':>5}{'记录文本字符':>10}{'证据坐标数':>9}")
    for note, rs in sorted(per_note.items(), key=lambda kv: -len(kv[1])):
        block = "\n".join(
            f"{r['label']}|{r['observation']}|{r['distinction']}|"
            f"{r['support_count']}|{[(e['note_id'], e['index']) for e in r['evidence']]}"
            for r in rs
        )
        n_ev = sum(len(r["evidence"]) for r in rs)
        print(f"{note[:8]:<10}{len(rs):>5}{len(block):>10}{n_ev:>9}")

    print("\n参考：A2 的 Prompt 约 35k 字符，输入约 20k token。")


if __name__ == "__main__":
    main()
