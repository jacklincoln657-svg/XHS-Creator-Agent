"""只读试算：按相似度排序后再切片，能把多少「本可合并」的记录放进同一片。

不调用 LLM。用 L1 产物作为输入，比较两种切片顺序：
- 原始顺序（现状）
- 相似度顺序（按证据重叠 + 文本相似做贪心聚类）

判据：两条记录若文本高度相似或证据高度重叠，视为「本可合并」。
统计这些配对在同片 / 跨片的比例。
"""
from __future__ import annotations

import difflib
import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "experiments" / "out" / "full_corpus"
SLICE = 40


def load(layer: int):
    data = json.loads((BASE / f"layer_{layer}.json").read_text(encoding="utf-8"))
    return data["outputs"] if isinstance(data, dict) else data


def evset(r) -> frozenset:
    return frozenset((e["note_id"], e["index"]) for e in r.get("evidence") or [])


def similar(a, b) -> float:
    """0..1：证据 Jaccard 与文本相似度取大者。"""
    ea, eb = evset(a), evset(b)
    jac = len(ea & eb) / len(ea | eb) if (ea | eb) else 0.0
    txt = difflib.SequenceMatcher(None, a["observation"], b["observation"]).ratio()
    return max(jac, txt)


def count_cross_slice(rows, threshold: float) -> tuple[int, int]:
    """返回 (相似配对总数, 跨片配对数)。"""
    n = len(rows)
    total = cross = 0
    for i in range(n):
        for j in range(i + 1, n):
            if similar(rows[i], rows[j]) < threshold:
                continue
            total += 1
            if i // SLICE != j // SLICE:
                cross += 1
    return total, cross


def cluster_order(rows, threshold: float):
    """贪心聚类：相似的放相邻，使它们落在同一片。"""
    remaining = list(range(len(rows)))
    out = []
    while remaining:
        seed = remaining.pop(0)
        group = [seed]
        rest = []
        for k in remaining:
            if similar(rows[seed], rows[k]) >= threshold:
                group.append(k)
            else:
                rest.append(k)
        remaining = rest
        out.extend(group)
    return [rows[i] for i in out]


def main() -> None:
    rows = load(1)
    print(f"L1 输入: {len(rows)} 条, 每片 {SLICE} ⇒ {len(range(0, len(rows), SLICE))} 片\n")
    print("阈值 | 相似配对 | 原始顺序跨片 | 聚类后跨片 | 改善")
    for th in (0.6, 0.7, 0.8, 0.9):
        total, cross_orig = count_cross_slice(rows, th)
        reordered = cluster_order(rows, th)
        _t2, cross_new = count_cross_slice(reordered, th)
        gain = f"{(1 - cross_new / cross_orig) * 100:.0f}%" if cross_orig else "-"
        print(f"{th:4.1f} | {total:8d} | {cross_orig:12d} | {cross_new:9d} | {gain}")


if __name__ == "__main__":
    main()
