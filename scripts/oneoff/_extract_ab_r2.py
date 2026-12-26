# -*- coding: utf-8 -*-
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
root = Path(__file__).resolve().parents[2] / "data/debug/direct_writer_prompt_ab_r2"
out = {}
for d in sorted((root / "raw_runs").iterdir()):
    if not d.is_dir():
        continue
    ps = d / "pair_summary.json"
    if not ps.exists():
        print(d.name, "NO pair")
        continue
    s = json.loads(ps.read_text(encoding="utf-8"))
    out[d.name] = {
        "A": s.get("A", {}).get("output"),
        "B": s.get("B", {}).get("output"),
        "cls": s.get("classification"),
        "order": s.get("order"),
    }
    print("====", d.name)
    for v in ("A", "B"):
        o = s.get(v, {}).get("output") or {}
        body = o.get("body") or ""
        print(f"--{v} type={o.get('content_type')} title={o.get('title')}")
        print(body)
        print()

(root / "_outputs_extract.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
)
print("wrote extract")
