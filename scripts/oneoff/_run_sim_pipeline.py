"""Phase D 驱动脚本：模拟创作者跑通 Module B 全链路。

一次跑完：
  Stage 2 分析（新建 an_sim_*）→ Stage 3 实验（mode=simulation）
  → 实验状态机走到 evaluated → Stage 4 候选 → 人工 promote
  → 落盘模拟 CreatorMemory

不 mock LLM：跨作品综合与实验措辞都走真实模型调用。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.models.module_b_analysis import ModuleBAnalyzeRequest  # noqa: E402
from app.services import creator_memory_review as review  # noqa: E402
from app.services import module_b_analysis_store as an_store  # noqa: E402
from app.services import module_b_experiment_store as exp_store  # noqa: E402
from app.services.creator_memory_candidates import (  # noqa: E402
    build_candidate_from_experiment,
)
from app.services.creator_memory_store import save_entry  # noqa: E402
from app.services.module_b_analysis_service import run_analysis  # noqa: E402
from app.services.module_b_experiments import build_experiments  # noqa: E402
from app.services.own_account_opencli import utc_now_iso  # noqa: E402
from app.services.own_account_store import load_dataset  # noqa: E402

DS_ID = "simds_history_creator_001"
YAML_ACCOUNT = "sim_history_creator"


def main() -> int:
    ds = load_dataset(DS_ID)
    if ds is None:
        print(f"dataset not found: {DS_ID}")
        return 1
    print(f"[1/6] Stage 2 分析：dataset={DS_ID} role={ds.account_role}")

    req = ModuleBAnalyzeRequest(
        dataset_id=DS_ID,
        max_notes_to_analyze=10,
        max_comments_per_note_for_llm=40,
        run_cross_work=True,
        run_candidates=True,
        run_single_semantics=True,
    )
    run = run_analysis(req)
    an_store.save_analysis(run)

    print(f"      analysis_id = {run.analysis_id}")
    print(f"      status       = {run.status}")
    print(f"      llm_usage    = {json.dumps(run.llm_usage, ensure_ascii=False)}")
    print(f"      step_status  = {json.dumps(run.step_status, ensure_ascii=False)}")
    print(f"      directions   = {len(run.account_synthesis.content_directions) if run.account_synthesis else 0}")
    syn = run.account_synthesis
    if syn:
        print(f"      dir_needs={len(syn.direction_needs)} cross_needs={len(syn.cross_direction_needs)}")
    sim_limits = [k for k in run.known_limits if "模拟身份" in k]
    print(f"      模拟身份限制声明 = {len(sim_limits)} 条")

    print(f"[2/6] Stage 3 实验生成：mode=simulation")
    now = utc_now_iso()
    exps, diags = build_experiments(run, ds, mode="simulation", now=now)
    exp_store.delete_experiments_by_analysis(run.analysis_id)
    for e in exps:
        exp_store.save_experiment(e)
    print(f"      实验数 = {len(exps)}")
    for d in diags[:10]:
        print(f"      diag: {d}")
    for e in exps:
        print(
            f"      - {e.experiment_id} scope={e.scope_level} "
            f"dirs={e.direction_ids} metric_state={e.metric_state} "
            f"supports={len(e.supporting_evidence)} counters={len(e.counter_evidence)}"
        )
        # 隔离断言：synthetic 不得进证据链
        bad = [
            r
            for r in list(e.supporting_evidence or []) + list(e.counter_evidence or [])
            if "SYNTHETIC" in (r.source or "").upper()
        ]
        assert not bad, f"synthetic 泄漏进证据链：{bad}"

    if not exps:
        print("!! 没有生成实验，无法继续")
        return 2

    exp = exps[0]
    print(f"[3/6] 实验状态机：{exp.experiment_id}")
    rec = exp_store.load_experiment(exp.experiment_id)
    now = utc_now_iso()
    rec = exp_store.apply_transition(rec, target="accepted", note="采纳", updated_at=now)
    rec = exp_store.apply_transition(
        rec,
        target="in_progress",
        adopted_change="按实验建议调整内容结构",
        note="开始执行",
        updated_at=now,
    )
    # 后续作品：用模拟身份下已有作品的 note_id 占位（模拟环境内的后续发布）
    followups = [w.note_id for w in (ds.works or [])[:2]]
    rec = exp_store.apply_transition(
        rec,
        target="completed",
        followup_note_ids=followups,
        note="已发布",
        updated_at=now,
    )
    rec = exp_store.apply_transition(
        rec,
        target="evaluated",
        conclusion="effective",
        conclusion_note="模拟环境下评论中该类追问明显增多",
        recorded_by="simulation_operator",
        note="评估有效",
        updated_at=now,
    )
    print(f"      status={rec.status} conclusion={rec.execution.conclusion}")

    print(f"[4/6] Stage 4 候选生成")
    entry, reason = build_candidate_from_experiment(rec, yaml_account_id=YAML_ACCOUNT)
    if entry is None:
        print(f"!! 候选生成失败：{reason}")
        return 3
    print(f"      owner_account_key = {entry.owner_account_key}")
    print(f"      account_role      = {entry.account_role}")
    print(f"      status            = {entry.status}")
    print(f"      assertion_level   = {entry.assertion_level}")
    print(f"      evidence_refs     = {len(entry.evidence_refs)}")
    print(f"      limitations       = {json.dumps(entry.limitations, ensure_ascii=False)}")

    print(f"[5/6] 人工审核 promote")
    reviewed = review.apply_review(
        entry,
        action="promote",
        review_note="模拟环境下人工确认有效",
        reviewed_by="simulation_operator",
        updated_at=utc_now_iso(),
    )
    print(f"      status          = {reviewed.status}")
    print(f"      assertion_level = {reviewed.assertion_level}")
    assert reviewed.assertion_level == "assessed", "一次人工确认不得升级为 established"
    assert reviewed.account_role == "simulated"

    print(f"[6/6] 落盘")
    saved = save_entry(reviewed.owner_account_key, reviewed)
    print(f"      saved = {saved.owner_account_key}/{saved.memory_id}")
    print(f"      path = data/raw/creator_memory/{saved.owner_account_key}/entries/{saved.memory_id}.json")
    print()
    print("PIPELINE_OK")
    print(json.dumps({
        "analysis_id": run.analysis_id,
        "experiment_id": rec.experiment_id,
        "memory_id": saved.memory_id,
        "owner_account_key": saved.owner_account_key,
        "status": saved.status,
        "assertion_level": saved.assertion_level,
        "llm_usage": run.llm_usage,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
