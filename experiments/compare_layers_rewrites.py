"""量化「证据集不变但表述被改写」的记录有多少，并检查改写是否只是措辞。

只读。
"""
from __future__ import annotations

import difflib
import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "experiments" / "out" / "full_corpus"


def load(layer: int):
    data = json.loads((BASE / f"layer_{layer}.json").read_text(encoding="utf-8"))
    return data["outputs"] if isinstance(data, dict) else data


def evset(r) -> frozenset:
    return frozenset((e["note_id"], e["index"]) for e in r.get("evidence") or [])


def main() -> None:
    for a, b in ((4, 5), (5, 6)):
        prev, cur = load(a), load(b)
        # 以证据集为键
        prev_by_ev = {}
        for r in prev:
            prev_by_ev.setdefault(evset(r), []).append(r)

        same_ev = 0
        text_changed = 0
        sims = []
        for r in cur:
            ev = evset(r)
            if not ev or ev not in prev_by_ev:
                continue
            same_ev += 1
            old = prev_by_ev[ev][0]["observation"]
            new = r["observation"]
            if "".join(old.split()) == "".join(new.split()):
                continue
            text_changed += 1
            sims.append(difflib.SequenceMatcher(None, old, new).ratio())

        print(f"L{a} -> L{b}")
        print(f"  证据集完全不变且仍存在的记录: {same_ev}")
        print(f"    其中表述被改写            : {text_changed}")
        if sims:
            sims.sort()
            print(f"    相似度 min/median/max     : {sims[0]:.3f} / {sims[len(sims)//2]:.3f} / {sims[-1]:.3f}")
            print(f"    相似度 < 0.95（实质改写）  : {sum(1 for s in sims if s < 0.95)}")
        print()

        # 抽样展示最不相似的一条
        if sims:
            worst = min(
                (
                    (difflib.SequenceMatcher(None, prev_by_ev[evset(r)][0]["observation"], r["observation"]).ratio(), r)
                    for r in cur
                    if evset(r) in prev_by_ev and "".join(prev_by_ev[evset(r)][0]["observation"].split()) != "".join(r["observation"].split())
                ),
                key=lambda p: p[0],
            )
            old = prev_by_ev[evset(worst[1])][0]["observation"]
            print(f"  [最不相似 相似度={worst[0]:.3f}]")
            print(f"    旧: {old[:220]}")
            print(f"    新: {worst[1]['observation'][:220]}")
            print()


if __name__ == "__main__":
    main()
