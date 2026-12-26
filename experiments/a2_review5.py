"""A2 第五轮审查：summary / limitations / description 越界，以及与第四轮的差异。

只读。用法：
    .venv\\Scripts\\python.exe experiments\\a2_review5.py
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "raw" / "a2_smoke"


def load(name: str) -> dict:
    return json.loads((OUT / name).read_text(encoding="utf-8"))


def main() -> None:
    r4, r5 = load("a2.json"), load("a2_round5.json")

    print("=== 契约字段 ===")
    for key in ("summary", "limitations", "overview"):
        v = r5.get(key)
        print(f"[{key}] ({len(v) if isinstance(v, str) else 'MISSING'} 字) {v}")

    print("\n=== 议题数与合并关系 ===")
    print(f"第四轮 topics={len(r4['topics'])}  第五轮 topics={len(r5['topics'])}")
    m4 = {m for t in r4["topics"] for m in t["merged_from"]}
    m5 = {m for t in r5["topics"] for m in t["merged_from"]}
    print(f"进入结果的局部议题 第四轮={len(m4)}/104  第五轮={len(m5)}/104")
    print(f"第五轮新增: {sorted(m5 - m4)}")
    print(f"第五轮丢失: {sorted(m4 - m5)}")

    print("\n=== 第五轮议题 ===")
    for i, t in enumerate(r5["topics"], start=1):
        src = len({m.rsplit('-t', 1)[0] for m in t["merged_from"]})
        print(f"[T{i}] {src} 源 [{t['relevance']}] {t['name']}")
        print(f"  desc : {t['description']}")
        print(f"  inter: {t['interpretation']}")

    print("\n=== 其他对象 ===")
    for key in ("controversy_axes", "discussion_patterns", "notable_phenomena"):
        print(f"{key}: 第四轮={len(r4[key])} 第五轮={len(r5[key])}")
    for p in r5["notable_phenomena"]:
        print(f"  - [{p['relevance']}] {p['description']} | {p['evidence_refs']}")


if __name__ == "__main__":
    main()
