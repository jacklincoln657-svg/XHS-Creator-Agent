"""只读分析：阶段 2 在 5 篇实验中的规模，以及分组设计的输入需求。

只读。不调用模型，不修改任何结果。
用法：
    .venv\\Scripts\\python.exe experiments\\b_stage2_scale.py
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "raw" / "b_stage2_smoke"


def load(tag: str) -> dict:
    return json.loads((SRC / f"stage2_{tag}.json").read_text(encoding="utf-8"))


def main() -> None:
    d = load("b5b")
    cross = d["cross_insights"]
    standalone = d["standalone_insights"]
    key = "reason" if standalone and "reason" in standalone[0] else "why_standalone"

    print(f"5 篇实验：cross={len(cross)} standalone={len(standalone)} "
          f"back={len(d.get('back_to_stage1') or [])}")
    print(f"cross 字段总字符：content={sum(len(c['content']) for c in cross)} "
          f"shared_ground={sum(len(c['shared_ground']) for c in cross)} "
          f"differences={sum(len(c['differences']) for c in cross)}")
    print(f"standalone {key} 总字符={sum(len(s[key]) for s in standalone)}")

    involved = {s["insight_id"] for c in cross for s in c["source_insights"]}
    print(f"被跨篇引用的洞察 {len(involved)} / 92")

    dist = Counter(len({s["note_id"] for s in c["source_insights"]}) for c in cross)
    print(f"跨篇条目涉及的笔记数分布: {dict(dist)}")

    pairs = Counter(
        tuple(sorted({s["note_id"][:8] for s in c["source_insights"]})) for c in cross
    )
    print("跨篇条目涉及的笔记组合：")
    for combo, n in pairs.most_common():
        print(f"  {n}× {combo}")

    # 分组假设：若按 4+4 分组，有多少跨篇条目跨越两组？
    notes = sorted({i["note_id"] for c in cross for i in c["source_insights"]})
    print(f"\n涉及笔记 {len(notes)} 篇：{[n[:8] for n in notes]}")


if __name__ == "__main__":
    main()
