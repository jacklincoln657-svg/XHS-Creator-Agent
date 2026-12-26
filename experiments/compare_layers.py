"""只读对比 L4/L5/L6：后两层到底做了什么，是否值得 340 秒。

不调用 LLM，不修改任何数据。
"""
from __future__ import annotations

import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "experiments" / "out" / "full_corpus"


def load(layer: int):
    data = json.loads((BASE / f"layer_{layer}.json").read_text(encoding="utf-8"))
    return data["outputs"] if isinstance(data, dict) else data


def norm(text: str) -> str:
    return "".join(str(text).split())


def main() -> None:
    for layer in (4, 5, 6):
        rows = load(layer)
        print(f"layer_{layer}: {len(rows)} records")
    print()

    for a, b in ((4, 5), (5, 6)):
        prev, cur = load(a), load(b)
        prev_obs = [norm(r["observation"]) for r in prev]
        cur_obs = [norm(r["observation"]) for r in cur]
        prev_set, cur_set = set(prev_obs), set(cur_obs)

        kept = prev_set & cur_set                     # 表述完全保留
        rewritten = len(cur_set - prev_set)           # 新表述
        dropped = len(prev_set - cur_set)

        # 证据总量：是否仍在整合
        ev_prev = {tuple(sorted((e["note_id"], e["index"]) for e in r.get("evidence") or [])) for r in prev}
        ev_cur = {tuple(sorted((e["note_id"], e["index"]) for e in r.get("evidence") or [])) for r in cur}
        ev_kept = len(ev_prev & ev_cur)

        # 多证据记录（真正被合并的）
        multi_prev = sum(1 for r in prev if len(r.get("evidence") or []) > 1)
        multi_cur = sum(1 for r in cur if len(r.get("evidence") or []) > 1)

        print(f"L{a} -> L{b}: {len(prev)} -> {len(cur)}")
        print(f"  表述完全保留 : {len(kept)}")
        print(f"  表述被改写   : {rewritten}")
        print(f"  表述消失     : {dropped}")
        print(f"  证据集完全一致: {ev_kept} / {len(ev_cur)}")
        print(f"  多证据记录   : {multi_prev} -> {multi_cur}")
        print()


if __name__ == "__main__":
    main()
