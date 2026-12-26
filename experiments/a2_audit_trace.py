"""A2 语义审查的**程序侧**辅助：追踪某个证据坐标来自哪个 A1 局部议题。

只读，不改任何数据。用法：
    .venv\\Scripts\\python.exe experiments\\a2_audit_trace.py <note_id:index> [...]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

A1_DIR = ROOT / "data" / "raw" / "a1_smoke"


def main() -> None:
    wanted = set(sys.argv[1:])
    if not wanted:
        raise SystemExit("用法: a2_audit_trace.py <note_id:index> [...]")

    for path in sorted(A1_DIR.glob("*.raw.txt")):
        note_id = path.name[: -len(".raw.txt")]
        data = json.loads(path.read_text(encoding="utf-8"))
        for i, topic in enumerate(data.get("local_topics") or [], start=1):
            hits = [
                f"{note_id}:{x}"
                for x in topic.get("evidence_refs") or []
                if f"{note_id}:{x}" in wanted
            ]
            if hits:
                print(f"{note_id}-t{i} | {topic.get('name')} | 命中 {hits}")
                print(f"    {topic.get('description')}")
        for anomaly in data.get("anomalies") or []:
            hits = [
                f"{note_id}:{x}"
                for x in anomaly.get("evidence_refs") or []
                if f"{note_id}:{x}" in wanted
            ]
            if hits:
                print(f"{note_id} ANOMALY | 命中 {hits}")
                print(f"    {anomaly.get('description')}")


if __name__ == "__main__":
    main()
