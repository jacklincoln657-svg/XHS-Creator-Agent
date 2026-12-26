"""Stage 3 修补验证脚本：账号级跨方向守卫的实际行为。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import importlib

t = importlib.import_module("tests.test_module_b_stage3_experiments")
from app.services.module_b_experiments import build_experiments


def dirs_of(run, notes):
    out = set()
    for d in run.account_synthesis.content_directions:
        for n in d.note_ids or []:
            if n in notes:
                out.add(d.direction_id)
    return sorted(out)


def main() -> int:
    ds, run, _, _ = t.simple_world.__wrapped__()

    print("=== 1. 正常夹具：合法实验仍应生成 ===")
    exps, diags = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        notes = {ev.note_id for ev in e.supporting_evidence}
        lim = [l for l in e.limitations if "跨方向" in l]
        print(f"  [{e.scope_level}] notes={sorted(notes)} dirs={dirs_of(run, notes)}")
        if lim:
            print(f"      limitation: {lim[0]}")
    print(f"  合计 {len(exps)} 条；账号级 {len([e for e in exps if e.scope_level=='account'])} 条")

    print()
    print("=== 2. 反例 A：声称跨两个方向，证据实际只落在一个方向 ===")
    fake = t._need(
        "need_fake_acc",
        "读者希望获得按难度分层的入门书单推荐",
        level="cross_direction",
        direction_ids=["dir_a", "dir_b"],
        direction_names=["历史书单推荐", "单本历史著作评介"],
        supports=[
            t._evidence("n1", "想要按难度分层的书单"),
            t._evidence("n2", "想知道这本适不适合入门"),
        ],
    )
    run.account_synthesis.cross_direction_needs = [fake]
    exps2, diags2 = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    acc = [e for e in exps2 if e.scope_level == "account"]
    print(f"  账号级实验数 = {len(acc)}（期望 0）")
    for d in diags2:
        if "rejected" in d:
            print(f"  DIAG: {d}")

    print()
    print("=== 3. 反例 B：单篇作品同时归属两个方向 ===")
    ds3, run3, _, _ = t.simple_world.__wrapped__()
    for d in run3.account_synthesis.content_directions:
        if d.direction_id == "dir_b":
            d.note_ids = ["n2"]
    fake3 = t._need(
        "need_fake_single",
        "读者希望获得按难度分层的入门书单推荐",
        level="cross_direction",
        direction_ids=["dir_a", "dir_b"],
        direction_names=["历史书单推荐", "单本历史著作评介"],
        supports=[t._evidence("n2", "想知道这本适不适合入门")],
    )
    run3.account_synthesis.cross_direction_needs = [fake3]
    exps3, diags3 = build_experiments(run3, ds3, use_llm=False, mode="official", now="t0")
    acc3 = [e for e in exps3 if e.scope_level == "account"]
    print(f"  账号级实验数 = {len(acc3)}（期望 0）")
    for d in diags3:
        if "rejected" in d or "skipped" in d:
            print(f"  DIAG: {d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
