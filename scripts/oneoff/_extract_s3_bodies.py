# -*- coding: utf-8 -*-
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
root = Path("data/debug/direct_expression_strategy_ab_s3")
out = {}
for cid in [
    "neutral_ln2_design",
    "neutral_vocaloid_release",
    "game_recommendation",
    "travel_guide",
    "co_living",
    "workplace",
]:
    pair = json.loads((root / "raw_outputs" / cid / "pair_summary.json").read_text(encoding="utf-8"))
    strat_path = root / "strategy_outputs" / f"{cid}.json"
    strat = json.loads(strat_path.read_text(encoding="utf-8")) if strat_path.exists() else {}
    print("=" * 60)
    print(cid)
    print("topic:", pair.get("confirmed_topic"))
    print("strategy:", strat.get("status"), (strat.get("strategy") or {}).get("genre"), (strat.get("strategy") or {}).get("stance"), (strat.get("strategy") or {}).get("structure"), (strat.get("strategy") or {}).get("first_person_policy"))
    for v in ("A", "B"):
        o = (pair.get(v) or {}).get("output") or {}
        print(f"\n--{v} type={o.get('content_type')} title={o.get('title')}")
        print(o.get("body") or "")
    out[cid] = {
        "topic": pair.get("confirmed_topic"),
        "A": (pair.get("A") or {}).get("output"),
        "B": (pair.get("B") or {}).get("output"),
        "strategy": strat.get("strategy"),
        "strategy_status": strat.get("status"),
        "A_status": (pair.get("A") or {}).get("status"),
        "B_status": (pair.get("B") or {}).get("status"),
    }
    print()

(root / "_outputs_extract.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
)
print("wrote extract")
