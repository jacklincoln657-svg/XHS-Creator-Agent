# -*- coding: utf-8 -*-
"""阶段五 · 步骤 10f：生成最终 comparison_table.csv（基于修正版判定）。只读+写表。"""
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import BLIND, OUT, log, read_json

final = read_json(BLIND / "final_verdicts.json")
rows = final["rows"]
csv_path = OUT / "comparison_table.csv"
fields = list(rows[0].keys())
with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=fields)
    w.writeheader()
    for r in rows:
        w.writerow(r)
log(f"comparison_table.csv 已更新（{len(rows)} 行，{len(fields)} 列）")

# 证据清单
ev = OUT / "evidence_manifest.json"
import json as _json
from stage5_common import utc_now

files = []
for p in sorted(OUT.rglob("*")):
    if p.is_file() and p.name != "evidence_manifest.json":
        files.append(
            {
                "path": p.relative_to(ROOT).as_posix(),
                "bytes": p.stat().st_size,
            }
        )
ev.write_text(
    _json.dumps(
        {
            "stage": "阶段五 · 跨题材创作质量对照验证",
            "generated_at": utc_now(),
            "tally": final["tally"],
            "by_genre": final["by_genre"],
            "files": files,
        },
        ensure_ascii=False,
        indent=2,
    ),
    encoding="utf-8",
)
log(f"evidence_manifest.json 已生成（{len(files)} 个证据文件）")
