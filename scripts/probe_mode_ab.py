"""临时诊断：三模式对照 —— 判定「popup 那 1.7s」是**浪费**还是**必要成本**。

⚠️ 临时诊断，不改生产代码。
三种模式，**每页按 现状 → 后移 → 等正文 顺序跑**（同一页轮流，抵消页面差异）：

| 模式 | 流程 | 检验 |
|---|---|---|
| A current  | goto → sleep → popup → body | 现状基线 |
| B bodyfirst| goto → sleep → body → popup | popup 那 1.7s 是"被动等主线程"（会转移给 body）还是"自身开销" |
| C waitbody | goto → sleep → 等正文 → popup → body | 主动等正文的成本是多少 |

判读：
- 若 B 的 body 变慢、popup 变快 ⇒ 等待是**不可避免的**，后移无收益
- 若 B 的 body 不慢、popup 也快 ⇒ 后移**直接省时间**
- 若 C 明显快 ⇒ 主动等正文最优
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
CONTENT_SELECTORS = ["#detail-desc", ".desc", ".note-text", "[id*='detail-desc']", ".note-content"]


async def do_popup(page):
    t = time.perf_counter()
    hit = False
    for sel in POPUP_SELECTORS:
        try:
            btn = page.locator(sel).first
            if await btn.count() == 0:
                continue
            if not await btn.is_visible(timeout=500):
                continue
            await btn.click(timeout=2000)
            await asyncio.sleep(0.3)
            hit = True
            break
        except Exception:
            continue
    return round((time.perf_counter() - t) * 1000, 1), hit


async def do_body(page):
    t = time.perf_counter()
    hit = -1
    for i, sel in enumerate(CONTENT_SELECTORS):
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                txt = await loc.inner_text()
                if txt and txt.strip():
                    hit = i
                    break
        except Exception:
            pass
    return round((time.perf_counter() - t) * 1000, 1), hit


async def do_wait(page):
    t = time.perf_counter()
    ok = False
    for sel in CONTENT_SELECTORS:
        try:
            await page.wait_for_selector(sel, timeout=5000, state="attached")
            ok = True
            break
        except Exception:
            continue
    return round((time.perf_counter() - t) * 1000, 1), ok


async def main() -> int:
    from playwright.async_api import async_playwright
    from app.services.xhs_playwright import open_xhs_context

    keywords = sys.argv[1] if len(sys.argv) > 1 else "小王子 狐狸 解读"
    limit = int(os.environ.get("PROBE_LIMIT", "10"))

    async with async_playwright() as p:
        session = await open_xhs_context(p, headless=True)
        page = session.context.pages[0] if session.context.pages else await session.context.new_page()
        try:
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

            rows = []
            for i, url in enumerate(uniq[:limit], 1):
                rec = {"index": i, "modes": {}}
                for mode in ("A_current", "B_bodyfirst", "C_waitbody"):
                    t = time.perf_counter()
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    except Exception as e:
                        print(f"[{i}] {mode} goto ERR", flush=True)
                        continue
                    goto_ms = round((time.perf_counter() - t) * 1000, 1)
                    await asyncio.sleep(0.35)

                    if mode == "A_current":
                        pop_ms, pop_hit = await do_popup(page)
                        body_ms, sel = await do_body(page)
                        wait_ms, w_ok = 0, None
                    elif mode == "B_bodyfirst":
                        body_ms, sel = await do_body(page)
                        pop_ms, pop_hit = await do_popup(page)
                        wait_ms, w_ok = 0, None
                    else:
                        wait_ms, w_ok = await do_wait(page)
                        pop_ms, pop_hit = await do_popup(page)
                        body_ms, sel = await do_body(page)

                    total = goto_ms + pop_ms + body_ms + wait_ms
                    rec["modes"][mode] = {
                        "goto_ms": goto_ms, "popup_ms": pop_ms, "body_ms": body_ms,
                        "wait_ms": wait_ms, "total_ms": total,
                        "body_selector_index": sel, "popup_hit": pop_hit, "wait_ok": w_ok,
                    }
                    print(
                        f"[{i}] {mode:11s} goto={goto_ms:6.0f} wait={wait_ms:5.0f} "
                        f"popup={pop_ms:7.1f} body={body_ms:6.1f} total={total:6.0f} sel={sel}",
                        flush=True,
                    )
                rows.append(rec)
        finally:
            await session.close()

    ts = time.strftime("%Y%m%d_%H%M%S")
    out = Path("data/debug") / f"stage3_mode_ab_{ts}.json"
    out.write_text(json.dumps({"rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[out] {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
