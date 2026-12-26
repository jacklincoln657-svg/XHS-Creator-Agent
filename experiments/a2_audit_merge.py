"""A2 语义审查的**程序侧**辅助：展开每个 A2 议题的 merged_from。

只读，不改任何数据。用法：
    .venv\\Scripts\\python.exe experiments\\a2_audit_merge.py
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
    index = {}
    for path in sorted(A1_DIR.glob("*.raw.txt")):
        note_id = path.name[: -len(".raw.txt")]
        data = json.loads(path.read_text(encoding="utf-8"))
        for i, topic in enumerate(data.get("local_topics") or [], start=1):
            index[f"{note_id}-t{i}"] = (
                topic.get("name") or "",
                len(topic.get("comment_indices") or []),
            )

    result = json.loads(A2_JSON.read_text(encoding="utf-8"))
    for n, topic in enumerate(result.get("topics") or [], start=1):
        print(f"[T{n}] {topic.get('name')}  ({topic.get('relevance')})")
        print(f"     {topic.get('description')}")
        for local_id in topic.get("merged_from") or []:
            name, size = index.get(local_id, ("?", 0))
            print(f"     <- {local_id} ({size:>3} 条) {name}")
        print(f"     evidence={topic.get('evidence_refs')}")
        print(f"     counter={topic.get('counter_evidence_refs')}")
        print(f"     interp: {topic.get('interpretation')}")
        print()


if __name__ == "__main__":
    main()
