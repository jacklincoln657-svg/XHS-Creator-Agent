"""临时诊断：验证「popup 后移」能否省时间，以及「拦截图片/媒体」是否有效。

⚠️ 临时诊断，不改生产代码。
⚠️ 同一批页面，两种模式交替跑（避免顺序偏差）：
   - normal  : 不拦截
   - blocked : 拦截 image / media / font
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

_ms_pw = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
_cur = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
if _ms_pw.is_dir() and (not _cur or "cursor-sandbox-cache" in _cur.replace("/", "\\").lower()):
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_ms_pw)

POPUP_SELECTORS = (".close-btn", ".modal-close", "[class*='close-icon']", "button.close")
BLOCK_TYPES = {"image", "media", "font"}


async def settle_cost(page):
    """复刻一次 _dismiss_popups：4 次 count() + is_visible。返回耗时与可见性。"""
    t = time.perf_counter()
    per_sel = []
    for sel in POPUP_SELECTORS:
        ts = time.perf_counter()
        btn = page.locator(sel).first
        n = await btn.count()
        vis = False
        if n > 0:
            try:
                vis = await btn.is_visible(timeout=500)
            except Exception:
                vis = False
        per_sel.append(
            {"selector": sel, "count": n, "visible": vis, "ms": round((time.perf_counter() - ts) * 1000, 1)}
        )
    return {"total_ms": round((time.perf_counter() - t) * 1000, 1), "per_selector": per_sel}


async def body_cost(page):
    """复刻正文提取：5 个选择器依次 count()+inner_text()。"""
    t = time.perf_counter()
    hit = -1
    for i, sel in enumerate(["#detail-desc", ".desc", ".note-text", "[id*='detail-desc']", ".note-content"]):
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                txt = await loc.inner_text()
                if txt and txt.strip():
                    hit = i
                    break
        except Exception:
            pass
    return {"total_ms": round((time.perf_counter() - t) * 1000, 1), "selector_index": hit}


async def main() -> int:
    from playwright.async_api import async_playwright
    from app.services.xhs_playwright import open_xhs_context

    keywords = sys.argv[1] if len(sys.argv) > 1 else "小王子 狐狸 解读"
    limit = int(os.environ.get("PROBE_LIMIT", "8"))

    async with async_playwright() as p:
        session = await open_xhs_context(p, headless=True)
        ctx = session.context
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            # ── 召回 ──────────────────────────────────────────
            urls = []
            for kw in [k.strip() for k in keywords.split(",") if k.strip()]:
                await page.goto(
                    "https://www.xiaohongshu.com/search_result/?keyword="
                    + kw.replace(" ", "%20") + "&source=web_explore_feed",
                    wait_until="domcontentloaded", timeout=25000,
                )
                await asyncio.sleep(1.5)
                await page.evaluate("window.scrollBy(0, 1400)")
                await asyncio.sleep(0.8)
                await page.evaluate("window.scrollBy(0, 1400)")
                await asyncio.sleep(0.8)
                got = await page.evaluate(
                    """() => {
                        const out = [];
                        document.querySelectorAll('a[href*="/search_result/"]').forEach(a => {
                            const h = a.getAttribute('href') || '';
                            if (h && h.includes('xsec_token')) out.push(h);
                        });
                        return Array.from(new Set(out));
                    }"""
                )
                for u in got:
                    if u.startswith("/"):
                        u = "https://www.xiaohongshu.com" + u
                    elif not u.startswith("http"):
                        continue
                    urls.append(u)
            seen, uniq = set(), []
            for u in urls:
                if u in seen:
                    continue
                seen.add(u)
                uniq.append(u)
            print(f"[recall] unique={len(uniq)}", flush=True)

            # ── 建一个拦截资源的 context ─────────────────────────
            bctx = await ctx.browser.new_context(
                viewport={"width": 1440, "height": 900},
                user_agent=await page.evaluate("() => navigator.userAgent"),
                locale="zh-CN",
            )
            await bctx.add_cookies(await ctx.cookies())
            bpage = await bctx.new_page()

            async def _route(route):
                if route.request.resource_type in BLOCK_TYPES:
                    await route.abort()
                else:
                    await route.continue_()

            await bctx.route("**/*", _route)

            rows = []
            for i, url in enumerate(uniq[:limit], 1):
                for mode in ("normal", "blocked"):
                    pg = page if mode == "normal" else bpage
                    t = time.perf_counter()
                    try:
                        await pg.goto(url, wait_until="domcontentloaded", timeout=20000)
                    except Exception as e:
                        print(f"[{i}] {mode} goto ERR {type(e).__name__}", flush=True)
                        continue
                    goto_ms = round((time.perf_counter() - t) * 1000, 1)
                    await asyncio.sleep(0.35)
                    popup = await settle_cost(pg)
                    body = await body_cost(pg)
                    rows.append({
                        "index": i, "mode": mode, "goto_ms": goto_ms,
                        "popup_ms": popup["total_ms"], "body_ms": body["total_ms"],
                        "total_ms": goto_ms + popup["total_ms"] + body["total_ms"],
                        "body_selector_index": body["selector_index"],
                        "any_visible": any(s["visible"] for s in popup["per_selector"]),
                        "per_selector": popup["per_selector"],
                    })
                    print(
                        f"[{i}] {mode:8s} goto={goto_ms:6.0f} popup={popup['total_ms']:7.1f} "
                        f"body={body['total_ms']:6.1f} total={rows[-1]['total_ms']:6.0f} "
                        f"selIdx={body['selector_index']} visible={rows[-1]['any_visible']}",
                        flush=True,
                    )
            await bctx.close()
        finally:
            await session.close()

    ts = time.strftime("%Y%m%d_%H%M%S")
    out = Path("data/debug") / f"stage3_settle_ab_{ts}.json"
    out.write_text(json.dumps({"rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[out] {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
