"""Stage 3 LIVE 验证：对演示账号的分析结果生成创作实验建议。

运行：.venv\Scripts\python.exe scripts\stage3_live_verify.py
不写入仓库数据目录以外的任何位置；生成的实验落在 data/raw/module_b_experiments。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.module_b_analysis_store import load_analysis
from app.services.module_b_experiment_store import delete_experiments_by_analysis, save_experiment
from app.services.module_b_experiments import build_experiments
from app.services.own_account_opencli import utc_now_iso
from app.services.own_account_store import load_dataset

ANALYSIS_ID = "an_23bad9c5742542cf"
DATASET_ID = "demo_6c55b9e40b364625"


def main() -> int:
    run = load_analysis(ANALYSIS_ID)
    if run is None:
        print(f"[FAIL] analysis not found: {ANALYSIS_ID}")
        return 1
    ds = load_dataset(run.dataset_id)
    if ds is None:
        print(f"[FAIL] dataset not found: {run.dataset_id}")
        return 1

    print(f"analysis={ANALYSIS_ID} dataset={ds.dataset_id} role={ds.account_role}")
    syn = run.account_synthesis
    print(
        f"directions={len(syn.content_directions if syn else [])} "
        f"direction_needs={len(syn.direction_needs if syn else [])} "
        f"cross_needs={len(syn.cross_direction_needs if syn else [])}"
    )

    for mode in ("official", "simulation"):
        print(f"\n===== mode={mode} =====")
        now = utc_now_iso()
        exps, diags = build_experiments(run, ds, mode=mode, now=now)
        print(f"experiments={len(exps)}")
        for d in diags:
            print(f"  DIAG {d}")
        delete_experiments_by_analysis(ANALYSIS_ID)
        for e in exps:
            save_experiment(e)
        for e in exps:
            print(f"\n--- {e.experiment_id} [{e.scope_level}] {e.title}")
            print(f"    dirs={e.direction_names}")
            print(f"    needs={e.source_need_ids}")
            print(f"    hypothesis={e.hypothesis[:120]}")
            print(f"    change_plan={e.change_plan[:140]}")
            print(f"    pass={e.pass_condition[:120]}")
            print(f"    fail={e.fail_condition[:120]}")
            print(f"    conf={e.confidence} ({e.confidence_reason})")
            print(f"    coverage={e.evidence_coverage} metric_state={e.metric_state}")
            if e.synthetic_notice:
                print(f"    SYNTHETIC_NOTICE={e.synthetic_notice}")
            for m in e.observation_metrics:
                print(
                    f"      METRIC {m.metric_name} kind={m.kind} unit={m.unit} "
                    f"baseline={m.baseline_value} synth={m.baseline_is_synthetic} "
                    f"available={m.available} ratio={m.caliber.ratio} "
                    f"window={m.stat_window!r}"
                )
                if not m.available:
                    print(f"        reason={m.unavailable_reason}")
            for ev in e.supporting_evidence[:3]:
                print(f"      EV [{ev.note_id}] {ev.excerpt[:70]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
