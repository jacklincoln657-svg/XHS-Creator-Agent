"""A2 两轮对比：只读，输出结构级对比。

用法：
    .venv\\Scripts\\python.exe experiments\\a2_compare.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

A1_DIR = ROOT / "data" / "raw" / "a1_smoke"
OUT = ROOT / "data" / "raw" / "a2_smoke"


def load(name: str) -> dict:
    return json.loads((OUT / name).read_text(encoding="utf-8"))


def main() -> None:
    index = {}
    for path in sorted(A1_DIR.glob("*.raw.txt")):
        note_id = path.name[: -len(".raw.txt")]
        data = json.loads(path.read_text(encoding="utf-8"))
        for i, topic in enumerate(data.get("local_topics") or [], start=1):
            index[f"{note_id}-t{i}"] = {
                "name": topic.get("name") or "",
                "comments": set((note_id, x) for x in topic.get("comment_indices") or []),
                "evidence": set(f"{note_id}#{x}" for x in topic.get("evidence_refs") or []),
            }
    all_comments = set().union(*(v["comments"] for v in index.values()))

    r1, r2 = load("a2_round1.json"), load("a2.json")
    for label, d in (("round1", r1), ("round2", r2)):
        merged = [m for t in d["topics"] for m in t["merged_from"]]
        covered = set().union(*(index[m]["comments"] for m in merged if m in index))
        single = sum(1 for t in d["topics"] if len(set(t["merged_from"])) == 1)
        print(
            f"{label}: topics={len(d['topics']):>2} merged_local={len(set(merged)):>3}/104 "
            f"single_source={single:>2} covered_cmts={len(covered):>3}/{len(all_comments)} "
            f"axes={len(d['controversy_axes'])} patterns={len(d['discussion_patterns'])} "
            f"phenomena={len(d['notable_phenomena'])}"
        )

    print("\n=== round2 逐议题 ===")
    for i, t in enumerate(r2["topics"], start=1):
        srcs = sorted({m.rsplit("-t", 1)[0][:8] for m in t["merged_from"]})
        print(f"T{i:<2} [{t['relevance']:<8}] {t['name']}")
        print(f"     sources={srcs} merged_from={len(t['merged_from'])}")
        print(f"     interp: {t['interpretation']}")

    print("\n=== round2 特殊现象 ===")
    for p in r2["notable_phenomena"]:
        print(f"- [{p['relevance']}] {p['description']}")
        print(f"  why: {p.get('why_notable')}")
        print(f"  ev: {p['evidence_refs']}")

    print("\n=== round2 争议轴 ===")
    for a in r2["controversy_axes"]:
        print(f"- [{a['relevance']}] {a['axis']}")
        for side in a["sides"]:
            print(f"    {side['stance']} | {[n[:8] for n in side['note_ids']]} | {side['evidence_refs']}")

    print("\n=== round2 未合并的局部议题 ===")
    merged = {m for t in r2["topics"] for m in t["merged_from"]}
    for local_id, info in index.items():
        if local_id not in merged:
            print(f"- {local_id} ({len(info['comments'])} 条) {info['name']}")


if __name__ == "__main__":
    main()
