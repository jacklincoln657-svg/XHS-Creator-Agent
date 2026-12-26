"""A2 第四轮人工审查辅助：展开议题、检查证据与 A1 异常绑定。

只读。用法：
    .venv\\Scripts\\python.exe experiments\\a2_review4.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

A1_DIR = ROOT / "data" / "raw" / "a1_smoke"
A2_JSON = ROOT / "data" / "raw" / "a2_smoke" / "a2.json"


def main() -> None:
    a1, anomaly_refs = {}, set()
    for path in sorted(A1_DIR.glob("*.raw.txt")):
        note_id = path.name[: -len(".raw.txt")]
        data = json.loads(path.read_text(encoding="utf-8"))
        for i, t in enumerate(data.get("local_topics") or [], start=1):
            a1[f"{note_id}-t{i}"] = t
        for a in data.get("anomalies") or []:
            anomaly_refs |= {f"{note_id}#{x}" for x in a.get("evidence_refs") or []}

    d = json.loads(A2_JSON.read_text(encoding="utf-8"))
    merged = {m for t in d["topics"] for m in t["merged_from"]}
    print(f"topics={len(d['topics'])} merged_local={len(merged)}/104")
    print(f"axes={len(d['controversy_axes'])} patterns={len(d['discussion_patterns'])} "
          f"phenomena={len(d['notable_phenomena'])}\n")

    for i, t in enumerate(d["topics"], start=1):
        tag = "多源" if len({m.rsplit('-t', 1)[0] for m in t['merged_from']}) > 1 else "单源"
        print(f"[T{i}] [{tag}] [{t['relevance']}] {t['name']}")
        print(f"  desc  : {t['description']}")
        print(f"  merged: {t['merged_from']}")
        print(f"  interp: {t['interpretation']}")
        print(f"  ev    : {t['evidence_refs']}  counter={t['counter_evidence_refs']}")
        print()

    print("=== notable_phenomena ===")
    for p in d["notable_phenomena"]:
        hit = [r for r in p["evidence_refs"] if r in anomaly_refs]
        miss = [r for r in p["evidence_refs"] if r not in anomaly_refs]
        print(f"- [{p['relevance']}] {p['description']}")
        print(f"  why: {p.get('why_notable')}")
        print(f"  ev : {p['evidence_refs']}  与 A1 异常坐标一致={hit}  不一致={miss}")

    print("\n=== 未进入 A2 的局部议题 ===")
    for local_id, t in a1.items():
        if local_id not in merged:
            print(f"- {local_id} ({len(t.get('comment_indices') or [])} 条) {t.get('name')}")


if __name__ == "__main__":
    main()
