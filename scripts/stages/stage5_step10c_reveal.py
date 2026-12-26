# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 10c：揭盲 + 最终判定

读取 mapping_hidden_until_round2.json，把盲评胜出映射回 A/B，
输出三档判定（改善 / 无差异 / 退化），并生成 comparison_table.csv。
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import BLIND, OUT, RUNS, log, read_json, utc_now, write_json

ROUND2 = BLIND / "round2_mapping.md"
CSV_PATH = OUT / "comparison_table.csv"

# 判定规则（预先写死）：
#   胜出方 = B（新版核） → 改善
#   胜出方 = A（旧版核） → 退化
#   平局                  → 无差异
# 附加：共情类题材（co_living / workplace / psych_low_phase）单独标注


def main() -> int:
    mapping = read_json(BLIND / "mapping_hidden_until_round2.json")["mapping"]
    r1 = read_json(BLIND / "round1_verdicts.json")
    verdicts = {v["case_id"]: v for v in r1["verdicts"]}

    lines = []
    lines.append("# 阶段五 · 揭盲对照与最终判定（Round 2）\n\n")
    lines.append(f"生成时间：{utc_now()}\n\n")
    lines.append(
        "> Round 1 盲评记录（`round1_notes.md`）已在未读取映射的情况下写成。\n"
        "> 本文件为揭盲后的对照结果。\n\n---\n\n"
    )

    rows: List[Dict[str, Any]] = []
    tally = {"改善": 0, "无差异": 0, "退化": 0}
    by_genre: Dict[str, Dict[str, int]] = {}

    for cid, v in verdicts.items():
        m = mapping.get(cid)
        if not m:
            continue
        winner_slot = v["winner"]
        winner_variant = m[winner_slot]  # "A" 或 "B"
        loser_variant = "B" if winner_variant == "A" else "A"

        if winner_variant == "B":
            verdict = "改善"
        elif winner_variant == "A":
            verdict = "退化"
        else:
            verdict = "无差异"
        tally[verdict] = tally.get(verdict, 0) + 1

        genre = v["genre"]
        by_genre.setdefault(genre, {"改善": 0, "无差异": 0, "退化": 0})
        by_genre[genre][verdict] += 1

        checks = read_json(RUNS / cid / "checks.json")
        ca = checks.get("A") or {}
        cb = checks.get("B") or {}

        rows.append(
            {
                "case_id": cid,
                "genre": genre,
                "stance": v["stance"],
                "fpp": v["fpp"],
                "blind_winner_slot": winner_slot,
                "blind_winner_variant": winner_variant,
                "blind_margin": v["margin"],
                "verdict": verdict,
                "A_content_type": ca.get("content_type"),
                "B_content_type": cb.get("content_type"),
                "A_body_chars": ca.get("body_chars"),
                "B_body_chars": cb.get("body_chars"),
                "A_fp_per_1k": ca.get("first_person_per_1k"),
                "B_fp_per_1k": cb.get("first_person_per_1k"),
                "A_unverified_exp": ca.get("unverified_experience_count"),
                "B_unverified_exp": cb.get("unverified_experience_count"),
            }
        )

        lines.append(f"\n## {cid}\n\n")
        lines.append(f"- 策略：genre={genre} / stance={v['stance']} / fpp={v['fpp']}\n")
        lines.append(f"- 盲评胜出：**{winner_slot}** → 对应 **{winner_variant} 组**（{verdict}）\n")
        lines.append(f"- 差距：{v['margin']}\n")
        lines.append(f"- 映射：X={m['X']} / Y={m['Y']}\n")
        lines.append(f"- 理由（盲评时写定）：{v['reason']}\n")
        lines.append("\n| 项 | A（旧核） | B（新核） |\n|---|---|---|\n")
        lines.append(
            f"| content_type | {ca.get('content_type')} | {cb.get('content_type')} |\n"
        )
        lines.append(f"| 正文字数 | {ca.get('body_chars')} | {cb.get('body_chars')} |\n")
        lines.append(
            f"| 第一人称/千字 | {ca.get('first_person_per_1k')} | {cb.get('first_person_per_1k')} |\n"
        )
        lines.append(
            f"| 无依据亲历句 | {ca.get('unverified_experience_count')} | {cb.get('unverified_experience_count')} |\n"
        )

    lines.append("\n---\n\n## 判定汇总\n\n")
    lines.append("| 判定 | 案例数 |\n|---|---|\n")
    for k in ("改善", "无差异", "退化"):
        lines.append(f"| {k} | {tally.get(k, 0)} |\n")
    lines.append("\n### 按 genre 分组\n\n| genre | 改善 | 无差异 | 退化 |\n|---|---|---|---|\n")
    for g, d in by_genre.items():
        lines.append(
            f"| {g} | {d['改善']} | {d['无差异']} | {d['退化']} |\n"
        )

    ROUND2.write_text("".join(lines), encoding="utf-8")
    write_json(
        BLIND / "round2_verdicts.json",
        {"rows": rows, "tally": tally, "by_genre": by_genre, "created_at": utc_now()},
    )

    with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        for r in rows:
            w.writerow(r)

    log(f"步骤 10c 完成：揭盲后判定 = {tally}")
    for r in rows:
        log(
            f"  {r['case_id']:26} 盲评胜出={r['blind_winner_slot']} → {r['blind_winner_variant']} 组  判定={r['verdict']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
