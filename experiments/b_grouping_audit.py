"""B 层只读归组审计：按主题关键词粗分 502 条记录，仅供审计参考。

只读。不修改 b_layer.json，不改 Prompt，不改 B 的代码。
⚠️ 这是**粗分**，不是 B 的成果：边界由关键词决定，同一记录可能命中多个主题。
用法：
    .venv\\Scripts\\python.exe experiments\\b_grouping_audit.py --group
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
B_LAYER = (
    ROOT / "data" / "raw" / "research_runs" / "07497440775948d7bfeea2760b1be3e6" / "b_layer.json"
)

#: 主题 -> 关键词。顺序即优先级，命中第一个即归属。
THEMES: list[tuple[str, tuple[str, ...]]] = [
    ("求职与待业", ("求职", "面试", "简历", "投递", "海投", "offer", "工作找不到", "找不到工作",
                 "岗位", "招聘", "HR", "秋招", "gap", "空窗", "社保", "失业", "上班", "职场")),
    ("疲惫与身体信号", ("疲惫", "累", "熬夜", "失眠", "睡", "身体", "牙龈", "颈椎", "抑郁", "焦虑症")),
    ("健康与金钱的取舍", ("健康", "钱", "财富", "世俗", "成功", "房", "经济", "存款", "赚钱")),
    ("死亡与意义", ("死亡", "死", "意义", "体验", "人生", "活着", "生命")),
    ("拖延、悬而未决与自我要求", ("拖延", "悬而未决", "完美", "开始", "庆祝", "小事", "行动", "准备")),
    ("内耗与情绪调节", ("内耗", "焦虑", "情绪", "心态", "放下", "念头", "比较", "评价")),
    ("家庭、婚育与责任", ("父母", "婚", "生育", "孩子", "家庭", "责任", "子女", "妈妈", "父母")),
    ("玄学、祭祖与命理", ("祭祖", "八字", "风水", "命", "玄学", "因果", "爬山", "祖先")),
    ("人际与他人", ("同事", "领导", "朋友", "室友", "噪音", "沟通")),
]


def _load() -> dict:
    return json.loads(B_LAYER.read_text(encoding="utf-8"))


def dump(start: int, end: int) -> None:
    for i, r in enumerate(_load()["records"]):
        if not start <= i < end:
            continue
        ev = ",".join(f"{e['note_id'][:8]}#{e['index']}" for e in r["evidence"])
        dist = f" || {r['distinction']}" if r["distinction"] else ""
        print(
            f"{i}|{r['relation']}|{r['support_count']}|{r['label']}|"
            f"{r['observation']}{dist}|{ev}"
        )


def group() -> None:
    records = _load()["records"]
    buckets: dict[str, list[int]] = {name: [] for name, _ in THEMES}
    buckets["未归类"] = []
    for i, r in enumerate(records):
        text = f"{r['label']}{r['observation']}"
        for name, keys in THEMES:
            if any(k in text for k in keys):
                buckets[name].append(i)
                break
        else:
            buckets["未归类"].append(i)

    notes = Counter(e["note_id"][:8] for r in records for e in r["evidence"])
    print(f"记录 {len(records)} 条，来自 {len(notes)} 篇笔记：{dict(notes)}")
    print(f"跨笔记合并的记录：{sum(1 for r in records if len({e['note_id'] for e in r['evidence']}) > 1)}\n")
    for name, idx in buckets.items():
        multi = sum(1 for i in idx if records[i]["support_count"] >= 2)
        print(f"{name}: {len(idx)} 条（其中 support>=2 的 {multi} 条）")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--group":
        group()
    else:
        dump(int(sys.argv[1]) if len(sys.argv) > 1 else 0, int(sys.argv[2]) if len(sys.argv) > 2 else 10**9)
