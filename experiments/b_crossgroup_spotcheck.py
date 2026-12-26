"""只读抽查：逐条打印有效跨组结论及其来源洞察全文，供人工语义核对。

不调用模型，不修改任何结果。
用法：
    .venv\\Scripts\\python.exe experiments\\b_crossgroup_spotcheck.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments"))

from b_stage2_grouped import GROUPS  # noqa: E402
from b_stage2_smoke import load_insights  # noqa: E402

OUT_DIR = ROOT / "data" / "raw" / "b_stage2_grouped"


def main() -> None:
    known = {i["insight_id"]: i for i in load_insights([n for g in GROUPS for n in g])}
    rep = json.loads((OUT_DIR / "audit.json").read_text(encoding="utf-8"))
    valid = rep["valid_cross_group"]

    for k, c in enumerate(valid, start=1):
        notes = {known[i]["note_id"][:8] for i in c["source_insight_ids"] if i in known}
        print("=" * 78)
        print(f"[{k}] {c['title']}   （{len(notes)} 篇：{sorted(notes)}）")
        print(f"  共同点：{c['shared_ground']}")
        print(f"  差异：{c['differences']}")
        print(f"  结论正文：{c['content']}")
        print("  来源洞察：")
        for sid in c["source_insight_ids"]:
            v = known.get(sid)
            if not v:
                continue
            print(f"    - {sid}  [{v['title']}]")
            print(f"      {v['content']}")
            if v["tensions"]:
                print(f"      差异：{v['tensions']}")


if __name__ == "__main__":
    main()
