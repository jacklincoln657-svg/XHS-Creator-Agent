"""只读：判断 L1-L6 各自是否有不可替代的价值。

三个问题：
1. 每层职责是否重复？
2. 哪些层真正完成跨记录证据整合，哪些主要在重写？
3. 在哪一层停止会损失什么？

只读，不调用 LLM。
"""
from __future__ import annotations

import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "experiments" / "out" / "full_corpus"


def load(layer: int):
    p = BASE / f"layer_{layer}.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    return data["outputs"] if isinstance(data, dict) else data


def evset(r) -> frozenset:
    return frozenset((e["note_id"], e["index"]) for e in r.get("evidence") or [])


def main() -> None:
    layers = {i: load(i) for i in range(1, 7)}
    final = layers[6]

    print("层 | 记录 | 多证据 | 证据总数 | 相对上层: 新增合并 | 表述改写 | 完全保留")
    print("-" * 92)
    for i in range(1, 7):
        cur = layers[i]
        multi = sum(1 for r in cur if len(evset(r)) > 1)
        ev_total = sum(len(evset(r)) for r in cur)
        if i == 1:
            print(f"L{i} | {len(cur):4d} | {multi:5d} | {ev_total:7d} |        - |        - |        -")
            continue
        prev = layers[i - 1]
        prev_ev = {evset(r) for r in prev}
        cur_ev = {evset(r) for r in cur}
        # 证据集「变大」= 至少两条上层证据被合到一起
        grown = sum(1 for e in cur_ev if e and not any(e <= p for p in prev_ev))
        prev_obs = {"".join(r["observation"].split()): r for r in prev}
        rewritten = sum(
            1 for r in cur
            if evset(r) in prev_ev
            and "".join(r["observation"].split()) not in prev_obs
        )
        kept = sum(1 for r in cur if "".join(r["observation"].split()) in prev_obs)
        print(f"L{i} | {len(cur):4d} | {multi:5d} | {ev_total:7d} | {grown:14d} | {rewritten:8d} | {kept:8d}")

    print()
    print("=== 各层证据是否最终保留在 L6 ===")
    final_ev = [evset(r) for r in final]
    for i in range(1, 7):
        cur = layers[i]
        # 该层的证据集是否能被 L6 某条记录完整包含
        covered = 0
        for r in cur:
            e = evset(r)
            if any(e <= f for f in final_ev):
                covered += 1
        print(f"L{i}: {covered}/{len(cur)} 证据集被 L6 完整包含")


if __name__ == "__main__":
    main()
