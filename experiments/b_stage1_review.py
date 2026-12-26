"""阶段 2 前的只读审查：检查 8 份阶段 1 成果是否足够支撑跨篇判断。

只读。不修改任何阶段 1 结果，不调用模型。
用法：
    .venv\\Scripts\\python.exe experiments\\b_stage1_review.py
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "raw" / "b_stage1_smoke"
#: 同一篇有多次运行时，只取最新一轮。6b0d8e11 有 r1/r2，6aafac47 只有 r1。
PICK = {
    "6a65b773": "r2",
    "6aafac47": "r1",
    "6ad07414": "r2",
    "6ad4db2b": "r2",
    "6af400a1": "r2",
    "6afc9b8b": "r2",
    "6afe9964": "r2",
    "6b0d8e11": "r2",
}


def load() -> list[dict]:
    out = []
    for stem, rnd in sorted(PICK.items()):
        path = SRC / f"{stem}_{rnd}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_stem"] = stem
        out.append(data)
    return out


def main() -> None:
    docs = load()
    total = 0
    print(f"{'笔记':<10}{'洞察':>5}{'记录':>5}{'tensions':>9}{'多记录':>7}{'单记录':>7}{'unassigned':>11}")
    for d in docs:
        ins = d.get("insights") or []
        total += len(ins)
        srids = [len(i.get("source_record_ids") or []) for i in ins]
        print(
            f"{d['_stem']:<10}{len(ins):>5}"
            f"{sum(srids):>5}"
            f"{sum(1 for i in ins if str(i.get('tensions') or '').strip()):>9}"
            f"{sum(1 for n in srids if n > 1):>7}"
            f"{sum(1 for n in srids if n == 1):>7}"
            f"{len(d.get('unassigned') or []):>11}"
        )
    print(f"\n洞察总数 {total}，篇数 {len(docs)}")

    # 标题重复：跨篇同名不一定错，但同名洞察很可能是可跨篇的强信号，也提示篇内是否过度拆分。
    titles = Counter(str(i.get("title") or "") for d in docs for i in d.get("insights") or [])
    dup = {t: c for t, c in titles.items() if c > 1 and t}
    print(f"\n重复标题 {len(dup)} 个：")
    for t, c in sorted(dup.items(), key=lambda kv: -kv[1]):
        print(f"  {c}× {t}")

    # 长度分布：过短的 content 往往是「换说法的记录」，不是完整洞察。
    lens = sorted(len(str(i.get("content") or "")) for d in docs for i in d.get("insights") or [])
    print(f"\ncontent 长度：最短 {lens[0]}，中位 {lens[len(lens) // 2]}，最长 {lens[-1]}")
    short = [
        (d["_stem"], i.get("title"), len(str(i.get("content") or "")))
        for d in docs
        for i in d.get("insights") or []
        if len(str(i.get("content") or "")) < 60
    ]
    print(f"少于 60 字符的洞察 {len(short)} 条")
    for row in short[:10]:
        print(f"  {row}")


if __name__ == "__main__":
    main()
