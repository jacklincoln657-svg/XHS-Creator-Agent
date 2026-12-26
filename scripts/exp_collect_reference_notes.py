"""一次性实验脚本：采集参考博主公开作品正文（独立 context + 间隔，限流即停）。

不修改任何生产代码。仅用于 CreatorReference 核心价值验证实验。
产出：data/raw/_exp_creator_ref/notes.json
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.models.schemas import SearchCrawlRequest
from app.services.creator_reference_homepage import recall_homepage_notes
from app.services.local_site_crawler_service import XHSCrawler
from app.services.xhs_playwright import open_xhs_context

HOMEPAGE = "https://www.xiaohongshu.com/user/profile/5ef1f0d60000000001001254"
OUT_DIR = pathlib.Path("data/raw/_exp_creator_ref")
GAP_SECONDS = 5.0
MAX_NOTES = 12
CONSEC_FAIL_LIMIT = 3


async def fetch_one(url: str):
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    session = None
    try:
        session = await open_xhs_context(pw, headless=True)
        context = session.context
        crawler = XHSCrawler(
            SearchCrawlRequest(
                keywords=["__probe__"],
                target_count=1,
                budget_tier="fast",
                skip_intent_gate=True,
            )
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await crawler._ensure_logged_in(page, context)
        detail = await context.new_page()
        try:
            note = await crawler._fetch_note_detail(
                detail, {"url": url, "author": None, "keyword": "probe"}
            )
        finally:
            await detail.close()
        if not note:
            return None
        return {
            "url": url,
            "title": note.title or "",
            "content": note.content or "",
            "publish_time": note.publish_time or "",
            "author": note.author or "",
        }
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass
        try:
            await pw.stop()
        except Exception:
            pass


async def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    home = await recall_homepage_notes(HOMEPAGE, scroll_rounds=5, max_urls=30)
    if home.get("homepage_visit") != "opened":
        print("ABORT homepage_visit =", home.get("homepage_visit"), home.get("error"))
        return 2
    notes = home.get("notes") or []
    urls = [n["url"] if isinstance(n, dict) else n for n in notes]
    urls = [u for u in urls if u]
    print("creator:", home.get("creator_name"), "| urls:", len(urls))
    if not urls:
        print("ABORT no urls (likely rate-limited)")
        return 3

    out = []
    fails = 0
    for i, url in enumerate(urls[:MAX_NOTES]):
        await asyncio.sleep(GAP_SECONDS)
        try:
            rec = await fetch_one(url)
        except Exception as e:
            rec = None
            print(f"[{i+1}] EXC {str(e)[:90]}")
        if not rec or not (rec.get("content") or "").strip():
            fails += 1
            print(f"[{i+1}] FAIL")
            if fails >= CONSEC_FAIL_LIMIT:
                print("ABORT 连续失败 %d 次，判定限流，停止采集" % fails)
                break
        else:
            fails = 0
            rec["note_id"] = url.split("/explore/")[-1].split("?")[0]
            out.append(rec)
            print(
                f"[{i+1}] OK len={len(rec['content'])} | {(rec.get('title') or '')[:44]}"
            )
            (OUT_DIR / "notes.json").write_text(
                json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8"
            )

    (OUT_DIR / "notes.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print("SAVED", len(out), "notes ->", OUT_DIR / "notes.json")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
