"""查看 L5/L6 中被合并的记录：它们去哪了，是否真的合并而非丢弃。

只读。
"""
from __future__ import annotations

import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "experiments" / "out" / "full_corpus"


def load(layer: int):
    data = json.loads((BASE / f"layer_{layer}.json").read_text(encoding="utf-8"))
    return data["outputs"] if isinstance(data, dict) else data


def main() -> None:
    for a, b in ((4, 5), (5, 6)):
        prev, cur = load(a), load(b)
        cur_obs = {"".join(str(r["observation"]).split()) for r in cur}
        lost = [r for r in prev if "".join(str(r["observation"]).split()) not in cur_obs]
        print(f"===== L{a} -> L{b}: {len(lost)} 条表述消失 =====")
        for r in lost[:4]:
            ev = {(e["note_id"], e["index"]) for e in r.get("evidence") or []}
            # 找出 L{b} 中吸收了它的证据的记录
            host = None
            for c in cur:
                cev = {(e["note_id"], e["index"]) for e in c.get("evidence") or []}
                if ev and ev <= cev:
                    host = c
                    break
            print(f"\n[消失] {r['observation'][:150]}")
            print(f"        证据 {len(ev)} 条")
            if host:
                print(f"[并入] {host['observation'][:150]}")
                print(f"       证据 {len({(e['note_id'], e['index']) for e in host.get('evidence') or []})} 条")
            else:
                print("[并入] ⚠️ 没有找到包含其全部证据的记录")
        print()


if __name__ == "__main__":
    main()
