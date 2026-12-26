"""
旁路：遍历 data/raw/notes/*.json，用 V2 评论观察者补全 comment_snapshot。

用法（项目根 + .venv）：
  python scripts/fill_comment_snapshots.py              # 只处理尚未有 snapshot 的
  python scripts/fill_comment_snapshots.py --force       # 全部重跑
  python scripts/fill_comment_snapshots.py --dry-run     # 只列将处理的文件
  python scripts/fill_comment_snapshots.py --live        # 真调 LLM（默认即 live；加 --dry-run 则不调）

只会把 title + comments_raw 送给 LLM，不会发送 raw_content。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.comment.comment_analyzer import analyze_comments  # noqa: E402
from app.services.note_bundle_store import (  # noqa: E402
    NOTES_DIR,
    list_note_ids,
    load_bundle,
    write_comment_snapshot,
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="覆盖已有 comment_snapshot")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不调 LLM")
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="最多处理 N 篇（0=不限制）",
    )
    args = parser.parse_args()

    ids = list_note_ids()
    if not ids:
        print(f"无 NoteBundle：{NOTES_DIR} 为空或不存在")
        return

    planned = []
    for nid in ids:
        bundle = load_bundle(nid)
        if bundle is None:
            continue
        if bundle.comment_snapshot is not None and not args.force:
            continue
        if not bundle.comments_raw:
            print(f"  skip {nid}: comments_raw 为空")
            continue
        planned.append(bundle)

    if args.limit > 0:
        planned = planned[: args.limit]

    print(
        json.dumps(
            {
                "notes_dir": str(NOTES_DIR),
                "total_files": len(ids),
                "to_analyze": len(planned),
                "ids": [b.note_id for b in planned],
                "feeds_llm": ["title", "comments_raw"],
                "never_sends": ["raw_content"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if args.dry_run or not planned:
        return

    for bundle in planned:
        print(f"\n=== analyze {bundle.note_id} · title={bundle.title[:40]!r} · comments={len(bundle.comments_raw)} ===")
        # 显式只传 title + comments；不读 raw_content
        snap = analyze_comments(
            bundle.comments_raw,
            note_title=bundle.title,
            max_comments=50,
            temperature=0.2,
        )
        write_comment_snapshot(bundle.note_id, snap)
        print(f"  → snapshot written · topic={snap.discussion_topic[:60]!r}")


if __name__ == "__main__":
    main()
