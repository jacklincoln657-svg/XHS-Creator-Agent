"""临时诊断：区分「popup 阶段的 3 秒」是**一次性等待**还是**连续阻塞**。

⚠️ **临时诊断**：不改任何生产代码，不改采集行为。
⚠️ 只在**同一页**上连续探测 5 次 DOM 操作，记录每次耗时。

判读：
| 观测 | 结论 | 改法 |
|---|---|---|
| ①慢 ②③④⑤都快 | 一次性等待（主线程忙完就空闲） | 后移 popup 有效 |
| ①慢 ②也慢 … 逐个变快 | 连续阻塞 | 后移无效，须显式等正文 |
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

# 与 hybrid_body_fetcher 完全一致（不改生产代码，只复制常量用于探测）
POPUP_SELECTORS = (".close-btn", ".modal-close", "[class*='close-icon']", "button.close")
CONTENT_SELECTORS = [
    "#detail-desc",
    ".desc",
    ".note-text",
    "[id*='detail-desc']",
    ".note-content",
]


async def probe_once(page):
    """复刻 _dismiss_popups 的一次完整调用：4 次 count()。"""
    t = time.perf_counter()
    per_sel = []
    found = False
    for sel in POPUP_SELECTORS:
        ts = time.perf_counter()
        btn = page.locator(sel).first
        n = await btn.count()
        dt = round((time.perf_counter() - ts) * 1000, 1)
        per_sel.append({"selector": sel, "count": n, "ms": dt})
        if n > 0:
            found = True
    return {
        "total_ms": round((time.perf_counter() - t) * 1000, 1),
        "per_selector": per_sel,
        "found_any": found,
    }


async def main() -> int:
    from playwright.async_api import async_playwright
    from app.services.xhs_playwright import open_xhs_context

    # 新鲜召回拿实时 URL（历史 xsec_token 可能过期）
    keywords = sys.argv[1] if len(sys.argv) > 1 else "小王子 狐狸 解读"
    kws = [k.strip() for k in keywords.split(",") if k.strip()]

    out = {
        "keywords": kws,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "notes": [],
    }

    async with async_playwright() as p:
        session = await open_xhs_context(p, headless=True)
        page = session.context.pages[0] if session.context.pages else await session.context.new_page()
        try:
            # ── 召回拿实时 URL ──────────────────────────────────
            urls = []
            # 用同一 page 搜索
            for kw in kws:
                await page.goto(
                    "https://www.xiaohongshu.com/search_result/?keyword="
                    + kw.replace(" ", "%20")
                    + "&source=web_explore_feed",
                    wait_until="domcontentloaded",
                    timeout=25000,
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
                print(f"[recall] {kw} -> {len(got)}", flush=True)
                if got:
                    print(f"  样例 href: {got[0][:130]}", flush=True)
                for u in got:
                    if u.startswith("/"):
                        u = "https://www.xiaohongshu.com" + u
                    elif not u.startswith("http"):
                        continue
                    urls.append(u)
            # 去重
            seen = set()
            uniq = []
            for u in urls:
                if u in seen:
                    continue
                seen.add(u)
                uniq.append(u)
            urls = uniq
            print(f"[recall] unique={len(urls)}")

            # ── 逐篇探测 ────────────────────────────────────────
            limit = min(len(urls), int(os.environ.get("PROBE_LIMIT", "8")))
            for i, url in enumerate(urls[:limit], 1):
                rec = {"index": i, "url_tail": url[-30:], "probes": [], "waits": []}
                t = time.perf_counter()
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                except Exception as e:
                    rec["goto_error"] = f"{type(e).__name__}"
                    rec["goto_ms"] = round((time.perf_counter() - t) * 1000, 1)
                    out["notes"].append(rec)
                    continue
                rec["goto_ms"] = round((time.perf_counter() - t) * 1000, 1)

                # 复刻采集器：sleep(0.25~0.5)
                await asyncio.sleep(0.35)

                # ── 连续 5 次探测 ──────────────────────────────
                for k in range(5):
                    pr = await probe_once(page)
                    pr["probe_index"] = k + 1
                    rec["probes"].append(pr)

                # ── 等正文元素出现，测其耗时 ────────────────────
                t = time.perf_counter()
                try:
                    await page.wait_for_selector(CONTENT_SELECTORS[0], timeout=8000, state="attached")
                    rec["waits"].append(
                        {"what": "wait_for_selector:#detail-desc", "ms": round((time.perf_counter() - t) * 1000, 1), "ok": True}
                    )
                except Exception as e:
                    rec["waits"].append(
                        {"what": "wait_for_selector:#detail-desc", "ms": round((time.perf_counter() - t) * 1000, 1), "ok": False,
                         "err": type(e).__name__}
                    )

                # ── 等之后再探测一次（验证「等完就快了」）────────
                rec["probes"].append(await probe_once(page))

                print(
                    f"[{i}] goto={rec['goto_ms']}ms  probes="
                    + "/".join(str(p["total_ms"]) for p in rec["probes"])
                    + f"  wait={rec['waits'][0]['ms']}ms(ok={rec['waits'][0]['ok']})"
                )
                out["notes"].append(rec)
        finally:
            await session.close()

    ts = time.strftime("%Y%m%d_%H%M%S")
    p_out = Path("data/debug") / f"stage3_popup_probe_{ts}.json"
    p_out.parent.mkdir(parents=True, exist_ok=True)
    p_out.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[out] {p_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
