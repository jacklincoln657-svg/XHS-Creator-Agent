"""只读试算：按笔记分组 + 跨组关联，是否显著降低单次调用规模。

只读。不调用模型，不修改任何结果或代码。
数据：5 篇实验（92 条洞察、13 条有效跨篇、64 条独立）。
用法：
    .venv\\Scripts\\python.exe experiments\\b_stage2_grouping_estimate.py
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "raw" / "b_stage2_smoke"


def load(tag: str) -> dict:
    return json.loads((SRC / f"stage2_{tag}.json").read_text(encoding="utf-8"))


def load_insights() -> dict[str, dict]:
    """复现阶段 2 的输入（不与模型交互）。"""
    import sys

    sys.path.insert(0, str(ROOT / "experiments"))
    from b_stage2_smoke import PICK, load_insights as li

    only = ["6ad4db2b", "6afe9964", "6aafac47", "6a65b773", "6ad07414"]
    return {i["insight_id"]: i for i in li(only)}


def chars(text: str) -> int:
    return len(text or "")


def est_tokens(c: int) -> int:
    """粗估：中文约 1 字 ≈ 0.7 token，英文/标点约 4 字符 1 token。仅作量级参考。"""
    return int(c * 0.75)


def valid_cross(d: dict, known: dict) -> list[dict]:
    out = []
    for ci in d["cross_insights"]:
        notes = {known[s["insight_id"]]["note_id"] for s in ci["source_insights"] if s["insight_id"] in known}
        if len(notes) >= 2:
            out.append(ci)
    return out


def scenario(name: str, groups: list[list[str]], d: dict, known: dict) -> None:
    cross = valid_cross(d, known)
    standalone = d["standalone_insights"]

    print(f"\n{'=' * 70}\n分组方案 {name}\n{'=' * 70}")

    # ── 局部阶段 ──
    print("\n[局部阶段]")
    for gi, g in enumerate(groups, start=1):
        ids = [i for i, v in known.items() if v["note_id"][:8] in g]
        c = sum(chars(v["title"]) + chars(v["content"]) + chars(v["tensions"]) for i, v in known.items() if i in ids)
        print(f"  组{gi} {g}: 洞察 {len(ids)} 条，输入字符 {c}")

    # 局部能否发现问题：现有结果是全局跑的，这里只统计归属
    print(f"  有效跨篇 {len(cross)} 条，字符 {sum(chars(c['content']) + chars(c['shared_ground']) + chars(c['differences']) for c in cross)}")
    print(f"  独立洞察 {len(standalone)} 条，字符 {sum(chars(s.get('reason') or s.get('why_standalone')) for s in standalone)}")
    print(f"  退回 {len(d.get('back_to_stage1') or [])} 条")
    restored = [s for s in standalone if '程序恢复' in (s.get('reason') or s.get('why_standalone') or '')]
    print(f"  同篇误合并作废后恢复的独立洞察：{len(restored)} 条")

    # ── 跨组阶段 ──
    cross_ids = {s["insight_id"] for c in cross for s in c["source_insights"]}
    payload: list[tuple[str, int]] = []
    for c in cross:
        payload.append((f"cross:{c['title']}", chars(c["content"]) + chars(c["shared_ground"]) + chars(c["differences"])))
    seen = set(cross_ids)
    n_dup = 0
    for s in standalone:
        sid = s["insight_id"]
        if sid in seen:
            n_dup += 1
            continue
        v = known.get(sid, {})
        payload.append((f"sa:{sid}", chars(v.get("title")) + chars(v.get("content"))))
        seen.add(sid)

    total = sum(p[1] for p in payload)
    full = sum(chars(v["title"]) + chars(v["content"]) + chars(v["tensions"]) for v in known.values())
    print("\n[跨组阶段]")
    print(f"  输入条目 {len(payload)}（有效跨篇 {len(cross)} + 独立 {len(payload) - len(cross)}），重复排除 {n_dup} 条")
    print(f"  输入字符 {total}，估算 token ≈ {est_tokens(total)}")
    print(f"  原始全量阶段 2 输入（225 条口径下此处为 92 条）：{full} 字符，估算 token ≈ {est_tokens(full)}")
    print(f"  压缩比例：{1 - total / full:.1%}" if full else "")


def main() -> None:
    d = load("b5b")
    known = load_insights()
    per_note: dict[str, int] = {}
    for v in known.values():
        per_note[v["note_id"][:8]] = per_note.get(v["note_id"][:8], 0) + 1
    order = sorted(per_note, key=lambda n: -per_note[n])
    print("笔记（按洞察数排序）：", {n: per_note[n] for n in order})

    scenario("3+2", [order[:3], order[3:]], d, known)
    scenario("2+3", [order[:2], order[2:]], d, known)


if __name__ == "__main__":
    main()
