"""验收：题材「萨宁」→ hybrid 深读落盘 NoteBundle →（可选）填 comment_snapshot。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# 避免 Cursor 沙箱 Playwright 路径；优先本机浏览器
_ms = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
if _ms.is_dir():
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_ms)

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from app.models.schemas import SearchCrawlRequest  # noqa: E402
from app.services.local_site_crawler_service import crawl_local_site_notes  # noqa: E402
from app.services.note_bundle_store import NOTES_DIR, list_note_ids, load_bundle  # noqa: E402


async def crawl() -> dict:
    req = SearchCrawlRequest(
        keywords=["萨宁", "S15 萨宁", "萨宁 LOL"],
        # 验收阶段不过滤话题词，避免列表标题无「萨宁」却被 DeepRank 整批打掉
        topic_words=[],
        min_comments=0,
        min_likes=0,
        min_favorites=0,
        target_count=5,
        budget_tier="fast",
        recall_backend="hybrid",
    )
    print("=== start crawl: 萨宁 ===", flush=True)
    resp = await crawl_local_site_notes(req)
    return {
        "research_status": resp.research_status,
        "research_message": resp.research_message,
        "evidence_level": resp.evidence_level,
        "count": resp.count,
        "recalled": resp.recalled,
        "preranked": resp.preranked,
        "deep_fetched": resp.deep_fetched,
        "used_keywords": resp.used_keywords,
        "titles": [i.title for i in resp.items],
        "urls": [i.url for i in resp.items],
    }


def summarize_notes() -> dict:
    ids = list_note_ids()
    rows = []
    for nid in ids:
        b = load_bundle(nid)
        if not b:
            continue
        rows.append(
            {
                "note_id": b.note_id,
                "title": b.title,
                "raw_len": len(b.raw_content or ""),
                "comments_n": len(b.comments_raw or []),
                "has_snapshot": b.comment_snapshot is not None,
                "likes": b.meta_metrics.likes,
            }
        )
    return {"notes_dir": str(NOTES_DIR), "n_files": len(ids), "files": rows}


def main() -> None:
    summary = asyncio.run(crawl())
    out_dir = ROOT / "data" / "debug"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "sanin_crawl_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    notes = summarize_notes()
    (out_dir / "sanin_notes_index.json").write_text(
        json.dumps(notes, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps({"crawl": summary, "notes": notes}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
