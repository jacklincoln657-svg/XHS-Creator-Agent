# -*- coding: utf-8 -*-
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.prepare_direct_ab_r2_neutrals import CASES, _assert_neutral, prepare_one

case = CASES[0]
print("check", _assert_neutral(case), flush=True)
frozen = prepare_one(case)
path = ROOT / "data/debug/direct_writer_prompt_ab_r2/frozen_inputs" / f"{frozen['case_id']}.json"
path.write_text(json.dumps(frozen, ensure_ascii=False, indent=2), encoding="utf-8")
print(frozen.get("status"), frozen.get("task_id"), frozen.get("error"), flush=True)
print("wrote", path, flush=True)
