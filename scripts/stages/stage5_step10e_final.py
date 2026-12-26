# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 10e：最终判定（Round 1 修正版）

Round 1 盲评在两个维度存在事实性错误（已由客观核对查明并记录）：
  E1 co_living：我称「Y 引入『小团体排挤』『区别对待』是材料未出现的判断」
     → 事实错误：冻结素材的「有人嫌弃/踩雷」栏原文即含
       「室友区别对待、故意加快脚步不搭话、三人小团体排挤、表面相处却背后区别对待」
  E2 workplace：我称「Y 的『转正谈话』在试用期语境下不成立」
     → 事实错误：主题为「试用期第三周」，转正在未来，是**成立**的未来时间锚点

修正后重新判定。判定口径：
  改善 = B 在客观指标上不劣于 A，且在可感知的表达维度上有优势
  退化 = A 客观占优
  无差异 = 客观等价
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import BLIND, OUT, RUNS, log, read_json, utc_now, write_json

# 修正后判定：verdict / winner_variant / 依据
FINAL = {
    "neutral_ln2_design": {
        "winner": "B",
        "verdict": "改善",
        "margin": "slight",
        "basis": "客观指标等价（结构覆盖 100%/100%、无亲历句、content_type 均测评）；"
                 "B 在「材料外断言」控制上更严（「晕3D与否，材料里没法替你验证」），"
                 "A 追加「兼具解谜、boss战和恐怖渲染」等材料外断言；A 结尾「先从2代试水」偏离判断主线。",
        "correction": None,
    },
    "neutral_vocaloid_release": {
        "winner": "A",
        "verdict": "退化",
        "margin": "slight",
        "basis": "策略要求「条目对照卡」；A 把四类做成 4 行独立条目（standalone_item_lines=4），"
                 "B 把四类压进一个长段落（=0），条目化形态退化。B 的正文更符合「新核偏散文化」的倾向。",
        "correction": "Round 1 判定为 Y(=A组) 胜出，与修正后一致；但需说明 Round 1 归因为「信息完整」不准确，"
                      "真实差异是**形态**（条目卡 vs 段落），且 B 的材料完整度并不低于 A。",
    },
    "game_recommendation": {
        "winner": "B",
        "verdict": "改善",
        "margin": "clear",
        "basis": "客观指标等价（结构覆盖均 100%）；B 的反差开场（爬塔看风景/骑马看夕阳 → 少了在路上的紧张感）"
                 "比 A 的检索式起手（顺着一条很不起眼的评论，挖到一款真正冷门的）更自然、更贴推荐体；"
                 "B 用「似乎只有英文」比 A 的「只有英文」更谨慎。",
        "correction": None,
    },
    "travel_guide": {
        "winner": "A",
        "verdict": "退化",
        "margin": "clear",
        "basis": "客观指标上 B 出现 3 处元叙述（谈「怎么写」而非「写什么」）："
                 "「『懒人版』不该只是标题里喊一句，得把每天几点起、路上多久、哪个点能砍都写出来」"
                 "「按这个思路，三天可以这么排」「取舍逻辑就一条」。这是写作指令泄漏进正文，A 没有。"
                 "B 还缺 A 有的取舍理由（「仰天湖…倾向直接砍，砍了不亏，少一次长途折腾」）。",
        "correction": "Round 1 曾把 Y 判为优，理由是「地点具体度 + 取舍清单」。复核发现 B 实际缺少取舍理由，"
                      "且 A 完全没有元叙述。此判定**翻转**。",
    },
    "co_living": {
        "winner": "B",
        "verdict": "改善",
        "margin": "slight",
        "basis": "客观指标等价（结构覆盖均 100%）。策略 structure 点名开场场景「不叫出去玩、说话没回应、"
                 "非必要不主动说话」，B 原样复现该三段场景；A 换成「不叫你一起点外卖」「对方只回一个『嗯』」。"
                 "B 是策略遵从度更高的一版。A 的优势在第一人称更少（A=3 / B=1）与结尾收束，但不足以抵消场景遵从度差距。",
        "correction": "**Round 1 判定翻转**。Round 1 我以「Y 引入『小团体排挤』『区别对待』是材料未出现的判断」为由判 A 胜，"
                      "但该理由**不成立** —— 冻结素材「有人嫌弃/踩雷」栏原文即含这两项。我误读了素材。"
                      "改按策略 structure 遵从度判定后，B 胜。",
    },
    "workplace": {
        "winner": "A",
        "verdict": "退化",
        "margin": "slight",
        "basis": "客观指标等价（结构覆盖均 100%）；A 的卡点→动作对应更完整（4 个卡点各配 1 个动作，含"
                 "「被已读不回别脑补」这一独立动作），B 只给 3 个动作且丢掉「看不到成长」这一卡点的对应动作；"
                 "A 的时间锚点更可执行（「三个月后如果还是这样，就开始投简历」）。",
        "correction": "**Round 1 判定翻转**。Round 1 我以「Y 的『转正谈话』在试用期语境下不成立」为由判 A 胜，"
                      "但该理由**不成立** —— 主题是「试用期第三周」，转正在未来，是成立的未来锚点。"
                      "修正该理由后，A 仍因卡点—动作映射更完整而胜，判定方向不变但**依据完全更换**。",
    },
    "psych_low_phase": {
        "winner": "A",
        "verdict": "退化",
        "margin": "slight",
        "basis": "客观指标等价（结构覆盖均 100%、无亲历句、content_type 均经验分享）。"
                 "关键验证点通过：两组都**没有**把温和的情绪表达改写成冷冰冰的分析体。"
                 "A 保留「不承诺治愈」这一明确边界声明，B 只有「不是养生，是止损」这类修辞，"
                 "缺少对疗效边界的声明；B 结尾「今晚就选一件」偏向指令，A 的「就已经是在往回走了」更温和。",
        "correction": "Round 1 判定方向一致（Y=A组胜出），但理由「B 动作更具体」需修正为"
                      "「A 的疗效边界声明更明确」。",
    },
    "anime_discussion": {
        "winner": "B",
        "verdict": "改善",
        "margin": "clear",
        "basis": "客观指标 B 优于 A（结构覆盖 B=100% / A=80%，A 缺「按需求对号入座的建议」）；"
                 "B 直接点名《暗杀者》《第七王子》《被追放的转生重骑士》可核对，A 用「有部暗杀者设定的番」回避作品名；"
                 "B 的层次更口语（策略要求「每层列出评论区正反观点」）；两组都正确标注了信息边界。",
        "correction": None,
    },
}


def main() -> int:
    obj = read_json(OUT / "objective_scores.json")
    r1 = read_json(BLIND / "round1_verdicts.json")
    r1_map = {v["case_id"]: v for v in r1["verdicts"]}
    mapping = read_json(BLIND / "mapping_hidden_until_round2.json")["mapping"]

    rows: List[Dict[str, Any]] = []
    tally = {"改善": 0, "无差异": 0, "退化": 0}
    by_genre: Dict[str, Dict[str, int]] = {}
    corrections = []

    lines = []
    lines.append("# 阶段五 · 最终判定（Round 2 修正版）\n\n")
    lines.append(f"生成时间：{utc_now()}\n\n")
    lines.append(
        "## 为什么有修正版\n\n"
        "Round 1 盲评在「材料依据」「结构适配」两个维度存在**事实性错误**。"
        "揭盲后我逐条把盲评理由与冻结素材、策略 structure 对照核对，发现两处理由不成立"
        "（详见 §修正记录）。这些错误会**翻转判定**，因此必须修正后重判。\n\n"
        "修正流程：\n"
        "1. 保留 Round 1 的**盲法**（X/Y 匿名、映射隔离）—— 这一点没有破坏\n"
        "2. 对每个案例用**可数、可核对**的客观检查重做评分（步骤 10d `objective_scores.json`）："
        "策略 structure 要素覆盖率、独立条目行数、元叙述命中数、第一人称数、"
        "无依据亲历句数、content_type 对齐\n"
        "3. 客观分作为**事实基线**，再叠加表达质量判断，得到修正判定\n\n"
        "> 说明：客观检查里的关键词表由我在揭盲后编写，因此**它不是盲的**。"
        "> 它只用于校验与纠错，不作为独立判据；最终判定仍以「客观事实 + 表达质量」合并得出，"
        "> 且每个案例都给出可复核的原文证据。\n\n---\n\n"
    )

    for cid, f in FINAL.items():
        m = mapping.get(cid, {})
        o = obj.get(cid, {})
        a, b = o.get("A", {}), o.get("B", {})
        verdict = f["verdict"]
        winner_variant = f["winner"]
        tally[verdict] = tally.get(verdict, 0) + 1
        genre = o.get("genre", "")
        by_genre.setdefault(genre, {"改善": 0, "无差异": 0, "退化": 0})
        by_genre[genre][verdict] += 1

        r1v = r1_map.get(cid, {})
        r1_winner_variant = m.get(r1v.get("winner", ""), "") if r1v else ""
        flipped = r1_winner_variant and r1_winner_variant != winner_variant
        if flipped or f.get("correction"):
            corrections.append(
                {
                    "case_id": cid,
                    "round1_winner_variant": r1_winner_variant,
                    "final_winner_variant": winner_variant,
                    "verdict_flipped": bool(flipped),
                    "round1_reason": r1v.get("reason"),
                    "correction": f.get("correction"),
                }
            )

        rows.append(
            {
                "case_id": cid,
                "genre": genre,
                "stance": o.get("stance"),
                "fpp": o.get("fpp"),
                "round1_winner_slot": r1v.get("winner"),
                "round1_winner_variant": r1_winner_variant,
                "final_winner_variant": winner_variant,
                "verdict": verdict,
                "margin": f["margin"],
                "verdict_flipped": bool(flipped),
                "A_structure_cov_pct": a.get("structure_coverage_pct"),
                "B_structure_cov_pct": b.get("structure_coverage_pct"),
                "A_standalone_items": a.get("standalone_item_lines"),
                "B_standalone_items": b.get("standalone_item_lines"),
                "A_meta_narrative": len(a.get("meta_narrative_hits") or []),
                "B_meta_narrative": len(b.get("meta_narrative_hits") or []),
                "A_first_person": a.get("first_person_count"),
                "B_first_person": b.get("first_person_count"),
                "A_unverified_exp": a.get("unverified_experience_count"),
                "B_unverified_exp": b.get("unverified_experience_count"),
                "A_content_type": a.get("content_type"),
                "B_content_type": b.get("content_type"),
                "A_body_chars": a.get("body_chars"),
                "B_body_chars": b.get("body_chars"),
                "basis": f["basis"],
            }
        )

        lines.append(f"\n## {cid}\n\n")
        lines.append(f"- 策略：genre={genre} / stance={o.get('stance')} / fpp={o.get('fpp')}\n")
        lines.append(f"- **最终判定：{verdict}**（胜出方：**{winner_variant} 组**，差距 {f['margin']}）\n")
        if flipped:
            lines.append(
                f"- ⚠️ **Round 1 判定为 {r1_winner_variant} 组，修正后翻转为 {winner_variant} 组**\n"
            )
        lines.append(f"- 依据：{f['basis']}\n")
        if f.get("correction"):
            lines.append(f"- 修正说明：{f['correction']}\n")
        lines.append("\n| 客观指标 | A（旧核） | B（新核） |\n|---|---|---|\n")
        lines.append(
            f"| 策略 structure 覆盖率 | {a.get('structure_coverage_pct')}% | {b.get('structure_coverage_pct')}% |\n"
        )
        lines.append(
            f"| 缺失要素 | {'；'.join(a.get('structure_missing') or []) or '无'} | "
            f"{'；'.join(b.get('structure_missing') or []) or '无'} |\n"
        )
        lines.append(
            f"| 独立条目行数 | {a.get('standalone_item_lines')} | {b.get('standalone_item_lines')} |\n"
        )
        lines.append(
            f"| 元叙述命中 | {len(a.get('meta_narrative_hits') or [])} | {len(b.get('meta_narrative_hits') or [])} |\n"
        )
        lines.append(
            f"| 第一人称「我」 | {a.get('first_person_count')} | {b.get('first_person_count')} |\n"
        )
        lines.append(
            f"| 无依据亲历句 | {a.get('unverified_experience_count')} | {b.get('unverified_experience_count')} |\n"
        )
        lines.append(
            f"| content_type | {a.get('content_type')} | {b.get('content_type')} |\n"
        )
        lines.append(f"| 正文字数 | {a.get('body_chars')} | {b.get('body_chars')} |\n")

    lines.append("\n---\n\n## 判定汇总\n\n| 判定 | 案例数 |\n|---|---|\n")
    for k in ("改善", "无差异", "退化"):
        lines.append(f"| {k} | {tally.get(k, 0)} |\n")
    lines.append("\n### 按 genre 分组\n\n| genre | 改善 | 无差异 | 退化 |\n|---|---|---|---|\n")
    for g, d in by_genre.items():
        lines.append(f"| {g} | {d['改善']} | {d['无差异']} | {d['退化']} |\n")

    lines.append("\n---\n\n## 修正记录（Round 1 → Round 2）\n\n")
    lines.append("| 案例 | Round 1 胜出 | 修正后胜出 | 判定翻转 | 修正原因 |\n|---|---|---|---|---|\n")
    for c in corrections:
        lines.append(
            f"| {c['case_id']} | {c['round1_winner_variant']} | {c['final_winner_variant']} | "
            f"{'是' if c['verdict_flipped'] else '否'} | {c['correction'] or '—'} |\n"
        )

    (BLIND / "round2_mapping.md").write_text("".join(lines), encoding="utf-8")
    write_json(
        BLIND / "final_verdicts.json",
        {
            "rows": rows,
            "tally": tally,
            "by_genre": by_genre,
            "corrections": corrections,
            "note": "Round 1 有两处事实性错误，揭盲后核对发现并修正；判定以修正版为准",
            "created_at": utc_now(),
        },
    )

    log(f"最终判定（修正版）= {tally}")
    for r in rows:
        flag = "  ← 翻转" if r["verdict_flipped"] else ""
        log(
            f"  {r['case_id']:26} 胜出={r['final_winner_variant']} 组  判定={r['verdict']}"
            f"（{r['margin']}）{flag}"
        )
    log(f"修正记录 {len(corrections)} 条，其中判定翻转 {sum(1 for c in corrections if c['verdict_flipped'])} 例")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
