# -*- coding: utf-8 -*-
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.direct.task_store import load_task

FR = Path("data/debug/direct_writer_prompt_ab_r2/frozen_inputs")
S3 = Path("data/debug/direct_expression_strategy_ab_s3")

for f in sorted(FR.glob("*.json")):
    d = json.loads(f.read_text(encoding="utf-8"))
    tid = d.get("task_id")
    t = load_task(tid) if tid else None
    a = json.loads((S3 / "raw_outputs" / f.stem / "A_response.json").read_text(encoding="utf-8"))
    b = json.loads((S3 / "raw_outputs" / f.stem / "B_response.json").read_text(encoding="utf-8"))
    st = json.loads((S3 / "strategy_outputs" / (f.stem + ".json")).read_text(encoding="utf-8"))["strategy"]
    print(
        f.stem.ljust(26),
        "task=", bool(t),
        "A=", a.get("status"),
        "B=", b.get("status"),
        "strategy=", st.get("genre"), "/", st.get("stance"),
    )
