"""
独立探测：评论区旁路分析（不挂主流程）

用法（项目根 + .venv）：
  python scripts/probe_comment_analyzer.py          # 只打印输入预览
  python scripts/probe_comment_analyzer.py --live   # 真调 LLM（需 .env 里 OPENAI_*）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.models.schemas import CommentAnalysisSnapshot  # noqa: E402
from app.services.comment.comment_analyzer import analyze_comments_as_dict  # noqa: E402


MOCK_NOTE_TITLE = "S15瑞士轮DAY1：别神话T0打野，体系不对照样送"

MOCK_RICH = [
    {"text": "同款踩坑了，前中期强势打野一到龙魂就没节奏", "likes": 320},
    {"text": "别神话T0，体系不对选了也是送", "likes": 280},
    {"text": "对面双人组数据好看不代表能开团，DAY1翻车好几队了", "likes": 210},
    {"text": "我觉得争议在于版本到底偏运营还是偏打架", "likes": 190},
    {"text": "出线混战才刚开始，A组其实没有稳的", "likes": 150},
    {"text": "这波分析说人话了，收藏了", "likes": 88},
    {"text": "不同意，打野节奏才是第一优先级", "likes": 76},
    {"text": "讨厌那种上来就教人必选某英雄的说教感", "likes": 65},
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live",
        action="store_true",
        help="真调 LLM；默认只预览输入与输出字段",
    )
    args = parser.parse_args()

    keys = list(CommentAnalysisSnapshot.model_fields.keys())
    if not args.live:
        print(
            json.dumps(
                {
                    "hint": "加 --live 才会把标题+评论送给 LLM（无效信息由 prompt 约束模型判断）",
                    "note_title": MOCK_NOTE_TITLE,
                    "input_preview": [c["text"] for c in MOCK_RICH[:5]],
                    "expected_keys": keys,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    print("=== live LLM ===")
    rich = analyze_comments_as_dict(
        MOCK_RICH,
        note_title=MOCK_NOTE_TITLE,
        max_comments=50,
        temperature=0.2,
    )
    print(json.dumps(rich, ensure_ascii=False, indent=2))

    out = ROOT / "data" / "debug" / "comment_analyzer_probe.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rich, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {out}")


if __name__ == "__main__":
    main()
