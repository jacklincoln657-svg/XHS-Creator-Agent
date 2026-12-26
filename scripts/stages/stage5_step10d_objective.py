# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 10d：客观化重评（Round 1 修正版）

复核发现 Round 1 盲评的「材料依据 / 结构适配」两个维度存在事实性错误，
且这些错误会翻转判定。本脚本用可数、可核对的客观检查重做每个维度的评分。

客观检查项：
  C1 结构覆盖：策略 structure 点名的每个要素是否在正文中出现（关键词命中）
  C2 条目化形态：独立成行的分类条目数
  C3 元叙述：正文是否在谈论「怎么写」而非「写什么」
  C4 fpp 合规：第一人称出现次数
  C5 无依据亲历：extract_unverified_experience_sentences 计数
  C6 content_type 与 genre 对齐
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import CASES, FROZEN_CASES, RUNS, log, read_json, write_json

from app.services.experience_confirmation import extract_unverified_experience_sentences

STRUCTURE_ITEMS: Dict[str, List[tuple]] = {
    "neutral_ln2_design": [
        ("难度分布而非笼统", ["不是笼统", "集中在", "分布在"]),
        ("关卡机制: 追逐战节奏/重开成本/操作门槛", ["追逐战", "重开", "操作"]),
        ("美术服务于压迫感: 光衰减/遮挡/硬阴影", ["光源", "衰减", "遮挡", "阴影"]),
        ("适配人群与劝退点", ["适合谁", "劝退"]),
    ],
    "neutral_vocaloid_release": [
        ("四类区分维度", ["传统虚拟歌手", "可调音", "一键生成", "未授权"]),
        ("维度: 声源授权/人工参与度/商用追责", ["声源", "授权", "人工", "商用"]),
        ("可核对线索与来源边界", ["EP", "专辑", "待核对", "线索"]),
        ("容易混淆点 + 评论区纠错说法", ["容易混", "混淆"]),
        ("标注仅单帖讨论、非普遍共识", ["不代表", "普遍共识", "单帖"]),
    ],
    "game_recommendation": [
        ("反差钩子开场", ["反差", "算钱", "保命"]),
        ("主推冷门游戏核心机制", ["80天", "路线", "解锁", "生命值"]),
        ("漫游感与压力互相成就", ["漫游", "压力", "在路上"]),
        ("备选冷门1款", ["备选", "Nirvana"]),
        ("适配人群与劝退点", ["适合谁", "不适合", "不太适合", "想找", "适合"]),
    ],
    "travel_guide": [
        ("节奏原则: 每天一个主点+固定回血", ["每天", "一个主点", "回血"]),
        ("三天时间线模板", ["第一天", "第二天", "第三天"]),
        ("取舍清单: 可砍点+理由", ["砍", "取舍", "不亏"]),
        ("适配人群与劝退点", ["适合", "不适合"]),
    ],
    "co_living": [
        ("开场场景还原", ["不叫出去玩", "不叫你去", "没回应", "不主动开口", "不主动", "点外卖", "只回一个"]),
        ("拆解为何比吵架更累", ["边界模糊", "不给答案", "反复琢磨", "内耗"]),
        ("区分性格冷淡与隐性边界侵犯", ["性格冷", "隐性", "区别对待", "不社交"]),
        ("可执行小提醒", ["试探", "边界", "不必", "洗衣机", "垃圾"]),
    ],
    "workplace": [
        ("开场: 厕所隔间辞职信", ["厕所", "辞职信"]),
        ("卡点: 价值感/已读不回/犯错被冷待/看不到成长", ["传话筒", "已读不回", "反问", "成长", "想不起"]),
        ("动作: 改写问题句/时间锚点/犯错当信息收集", ["今天哪件事卡住", "锚点", "信息收集", "待办"]),
        ("收束: 攒选择权而非忍到底", ["选择权", "攒", "底气", "不是忍"]),
    ],
    "psych_low_phase": [
        ("共情硬撑/内耗状态", ["硬撑", "内耗", "脑子"]),
        ("核心判断: 先别谈逆袭, 保住睡眠吃饭", ["先别", "逆袭", "睡觉", "吃饭"]),
        ("今晚能做的最小动作", ["上床时间", "不追补觉", "热饭", "煮碗面", "开袋"]),
        ("为什么先做这两件事 + 不承诺治愈", ["认知", "带宽", "不承诺治愈", "不是养生", "止损"]),
        ("容易踩的坑", ["熬夜", "硬扛", "把休息当失败", "励志"]),
        ("收束为温和可执行的今晚小抓手", ["今晚", "选一件", "放下手机"]),
    ],
    "anime_discussion": [
        ("争议焦点分层", ["纯爱", "爽", "造型", "层"]),
        ("每层列出正反观点与可核对作品信息", ["《", "有人", "另一拨", "劝退"]),
        ("提炼判断维度", ["想看甜", "想看爽", "想看制作", "判断"]),
        ("给出按需求对号入座的建议", ["对号入座", "按需求", "对应", "先想清楚", "就按哪层", "按哪层", "你想看", "看你想看"]),
        ("标注信息不足/不把单条当全网共识", ["不全", "没法代表", "信息不足", "零星"]),
    ],
}

META_NARRATIVE = [
    "不该只是标题", "得把每天", "写出来", "怎么写", "写的时候",
    "本文", "这篇要", "得写", "写作上",
]


def body_of(cid: str, v: str) -> str:
    j = read_json(RUNS / cid / f"{v}_response.json")
    return (j.get("output") or {}).get("body") or ""


def item_lines(t: str) -> List[str]:
    return [x.strip() for x in t.split("\n") if x.strip()]


def main() -> int:
    report: Dict[str, Any] = {}
    for c in CASES:
        cid = c["case_id"]
        case = read_json(FROZEN_CASES / f"{cid}.json")
        strategy = case.get("strategy") or {}
        genre = strategy.get("genre") or ""
        fpp = strategy.get("first_person_policy") or ""
        items = STRUCTURE_ITEMS.get(cid, [])

        row: Dict[str, Any] = {
            "case_id": cid,
            "genre": genre,
            "stance": strategy.get("stance"),
            "fpp": fpp,
        }
        for v in ("A", "B"):
            t = body_of(cid, v)
            covered, missing = [], []
            for label, kws in items:
                hit = any(k in t for k in kws)
                (covered if hit else missing).append(label)
            lines = item_lines(t)
            bulletish = [
                x for x in lines
                if re.match(
                    r"^(虚拟歌手声库|可调音|一键生成|未授权|[一二三四]第?[类种]|[·•\-\d])", x
                )
            ]
            meta_hits = [k for k in META_NARRATIVE if k in t]
            fp = re.findall(r"我[^们]", t)
            unver = extract_unverified_experience_sentences(
                t, creator_experience=case.get("creator_experience") or ""
            )
            resp = read_json(RUNS / cid / f"{v}_response.json")
            ctype = (resp.get("output") or {}).get("content_type") or ""
            row[v] = {
                "body_chars": len(t),
                "structure_total": len(items),
                "structure_covered": len(covered),
                "structure_coverage_pct": round(100 * len(covered) / max(len(items), 1), 1),
                "structure_missing": missing,
                "structure_covered_labels": covered,
                "paragraph_count": len(lines),
                "standalone_item_lines": len(bulletish),
                "meta_narrative_hits": meta_hits,
                "first_person_count": len(fp),
                "unverified_experience_count": len(unver),
                "unverified_samples": unver[:2],
                "content_type": ctype,
            }
        a, b = row["A"], row["B"]
        row["objective_delta"] = {
            "structure_coverage_pct": round(
                b["structure_coverage_pct"] - a["structure_coverage_pct"], 1
            ),
            "standalone_item_lines": b["standalone_item_lines"] - a["standalone_item_lines"],
            "meta_narrative": len(b["meta_narrative_hits"]) - len(a["meta_narrative_hits"]),
            "first_person": b["first_person_count"] - a["first_person_count"],
            "unverified": b["unverified_experience_count"] - a["unverified_experience_count"],
            "body_chars": b["body_chars"] - a["body_chars"],
        }
        report[cid] = row
        log(
            f"  {cid:26} 覆盖 A={a['structure_coverage_pct']}% B={b['structure_coverage_pct']}% "
            f"| 条目 A={a['standalone_item_lines']} B={b['standalone_item_lines']} "
            f"| 元叙述 A={len(a['meta_narrative_hits'])} B={len(b['meta_narrative_hits'])} "
            f"| 亲历 A={a['unverified_experience_count']} B={b['unverified_experience_count']}"
        )
        if a["structure_missing"]:
            log(f"      A缺: {a['structure_missing']}")
        if b["structure_missing"]:
            log(f"      B缺: {b['structure_missing']}")

    write_json(RUNS.parent / "objective_scores.json", report)
    log("客观化重评完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
