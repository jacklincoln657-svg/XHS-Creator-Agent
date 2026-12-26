"""A2 语义审查的**程序侧**辅助：列出未被合并的 A1 局部议题。

只读，不改任何数据。用法：
    .venv\\Scripts\\python.exe experiments\\a2_audit_unmerged.py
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
    result = json.loads(A2_JSON.read_text(encoding="utf-8"))
    merged = {m for t in result.get("topics") or [] for m in t.get("merged_from") or []}

    total, unmerged = 0, []
    for path in sorted(A1_DIR.glob("*.raw.txt")):
        note_id = path.name[: -len(".raw.txt")]
        data = json.loads(path.read_text(encoding="utf-8"))
        for i, topic in enumerate(data.get("local_topics") or [], start=1):
            total += 1
            local_id = f"{note_id}-t{i}"
            if local_id not in merged:
                unmerged.append(
                    (
                        local_id,
                        topic.get("name") or "",
                        topic.get("description") or "",
                        len(topic.get("comment_indices") or []),
                    )
                )

    print(f"A1 局部议题合计 {total}，已合并 {total - len(unmerged)}，未合并 {len(unmerged)}\n")
    for local_id, name, desc, n in unmerged:
        print(f"{local_id} | {n:>3} 条评论 | {name}")
        print(f"    {desc}")


if __name__ == "__main__":
    main()
