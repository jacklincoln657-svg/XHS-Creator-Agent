"""主页列表薄适配：goto 公开主页 → 滚动 → 抽笔记 URL。不走关键词搜索。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.models.schemas import SearchCrawlRequest
from app.services.creator_reference_urls import extract_note_urls_from_hrefs, parse_homepage_url
from app.services.xhs_playwright import login_hint, open_xhs_context, profile_ready


async def _collect_hrefs(page) -> List[str]:
    try:
        hrefs = await page.eval_on_selector_all(
            "a[href]",
            "els => els.map(e => e.getAttribute('href') || '').filter(Boolean)",
        )
        return [str(h) for h in (hrefs or [])]
    except Exception:
        return []


async def _read_creator_name(page) -> Optional[str]:
    selectors = (
        ".user-name",
        ".user-nickname",
        ".name-detail",
        "h1",
        "[class*='user-name']",
        "[class*='nickname']",
    )
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                text = (await loc.inner_text(timeout=800) or "").strip()
                if text and len(text) < 80:
                    return text.split("\n")[0].strip()
        except Exception:
            continue
    try:
        title = await page.title()
        if title:
            return title.split("-")[0].strip()[:80] or None
    except Exception:
        pass
    return None


async def recall_homepage_notes(
    homepage_url: str,
    *,
    scroll_rounds: int = 4,
    max_urls: int = 24,
) -> Dict[str, Any]:
    """打开账号主页并抽出笔记链接。失败时返回分项状态，不抛给上层伪装成搜索结果。"""
    canon, creator_id = parse_homepage_url(homepage_url)
    result: Dict[str, Any] = {
        "homepage_url": canon,
        "creator_id": creator_id,
        "creator_name": None,
        "homepage_visit": "not_started",
        "list_extract": "not_attempted",
        "scroll_rounds_used": 0,
        "notes": [],
        "error": None,
    }
    if not profile_ready():
        result["homepage_visit"] = "failed"
        result["error"] = login_hint()
        return result

    from playwright.async_api import async_playwright
    from app.services.local_site_crawler_service import XHSCrawler

    pw = await async_playwright().start()
    session = None
    crawler = XHSCrawler(
        SearchCrawlRequest(
            keywords=["__probe__"],
            target_count=1,
            budget_tier="fast",
            skip_intent_gate=True,
        )
    )
    try:
        session = await open_xhs_context(pw, headless=True)
        context = session.context
        page = context.pages[0] if context.pages else await context.new_page()
        await crawler._ensure_logged_in(page, context)
        try:
            await page.goto(canon, wait_until="domcontentloaded", timeout=25000)
        except Exception as e:
            result["homepage_visit"] = "unreachable"
            result["error"] = f"主页打不开：{e}"
            return result

        result["homepage_visit"] = "opened"
        if await crawler._looks_like_login_wall(page):
            result["homepage_visit"] = "login_wall"
            result["error"] = "打开主页时碰到登录/验证墙，未改走关键词搜索。"
            return result

        rounds = max(1, min(int(scroll_rounds), 8))
        await crawler._scroll_page(page, rounds=rounds)
        result["scroll_rounds_used"] = rounds
        result["creator_name"] = await _read_creator_name(page)
        notes = extract_note_urls_from_hrefs(await _collect_hrefs(page), limit=max_urls)
        result["notes"] = notes
        result["list_extract"] = "extracted" if notes else "empty"
        if not notes:
            result["error"] = "主页已打开，但没有抽到笔记链接。可粘贴该账号下的笔记 URL 补样。"
        return result
    except Exception as e:
        if result["homepage_visit"] == "not_started":
            result["homepage_visit"] = "failed"
        elif result["list_extract"] == "not_attempted":
            result["list_extract"] = "failed"
        result["error"] = str(e)
        return result
    finally:
        try:
            if session is not None:
                await session.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


async def fetch_note_via_playwright(note_url: str) -> Dict[str, Any]:
    """复用现有 PlaywrightRecallAdapter.fetch_note，不改详情解析。"""
    from app.services.research.adapters.playwright_adapter import PlaywrightRecallAdapter

    adapter = PlaywrightRecallAdapter()
    try:
        detail = await adapter.fetch_note(note_url)
        return {
            "success": bool(detail.success),
            "title": detail.title or "",
            "content": detail.content or "",
            "likes": int(detail.likes or 0),
            "collects": int(detail.favorites or 0),
            "comments_count": int(detail.comments or 0),
            "author": detail.author,
            "publish_time": detail.publish_time,
            "url": detail.url or note_url,
            "error": detail.error,
            "has_comment_bodies": bool(getattr(detail, "has_comment_bodies", False)),
        }
    finally:
        await adapter.aclose()


async def try_fetch_comments(note_url: str, *, limit: int = 30) -> List[str]:
    """评论不是主路径：Playwright 无评论文本时尝试 OpenCLI；失败则空列表。"""
    try:
        from app.services.research.adapters.factory import create_recall_adapter

        adapter = create_recall_adapter("opencli")
        try:
            res = await adapter.fetch_comments(note_url, limit=limit)
            if not res.success:
                return []
            out = []
            for c in res.comments or []:
                text = c if isinstance(c, str) else str(getattr(c, "text", "") or "")
                if text.strip():
                    out.append(text.strip())
            return out[:limit]
        finally:
            closer = getattr(adapter, "aclose", None)
            if closer:
                await closer()
    except Exception:
        return []
