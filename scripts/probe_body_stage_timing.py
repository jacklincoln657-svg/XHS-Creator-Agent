"""临时诊断脚本：只跑「召回 + 正文抓取」，测量单篇耗时构成。

⚠️ **临时诊断**：不改变任何采集行为，仅采集分阶段计时数据。
⚠️ **不调用 v7**（相关性判断）⇒ **零 LLM 成本**。
⚠️ 输出落盘到 data/debug/stage3_timing_*.json。

用法：
    .venv\\Scripts\\python.exe scripts\\probe_body_stage_timing.py --keywords "小王子 狐狸 解读" --limit 30
"""

from __future__ import annotations

import argparse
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


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keywords", required=True, help="逗号分隔的检索词")
    ap.add_argument("--limit", type=int, default=30, help="最多抓取多少篇正文")
    ap.add_argument("--out", default="", help="输出文件路径")
    args = ap.parse_args()

    from playwright.async_api import async_playwright

    from app.models.schemas import SearchCrawlRequest
    from app.services.local_site_crawler_service import XHSCrawler
    from app.services.research.hybrid_body_fetcher import HybridBodyFetcher
    from app.services.xhs_playwright import open_xhs_context

    kws = [k.strip() for k in args.keywords.split(",") if k.strip()]
    req = SearchCrawlRequest(
        keywords=kws,
        target_count=args.limit,
        budget_tier="standard",
        recall_backend="hybrid",
        skip_intent_gate=True,
    )

    crawler = XHSCrawler(req)
    out = {
        "keywords": kws,
        "limit": args.limit,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "recall": {},
        "body": {},
        "per_note": [],
    }

    async with async_playwright() as p:
        session = await open_xhs_context(p, headless=True)
        page = session.context.pages[0] if session.context.pages else await session.context.new_page()
        try:
            await crawler._ensure_logged_in(page, session.context)

            # ── 召回 ────────────────────────────────────────────────
            t_recall = time.monotonic()
            cards = []
            for kw in kws:
                got = await crawler._recall_via_backend(page, kw)
                print(f"[recall] {kw} -> {len(got)}")
                cards.extend(got)
            # 去重（按 url）
            seen = set()
            uniq = []
            for c in cards:
                u = (c.url or "").strip()
                if not u or u in seen:
                    continue
                seen.add(u)
                uniq.append(c)
            out["recall"] = {
                "total": len(cards),
                "unique": len(uniq),
                "elapsed_sec": round(time.monotonic() - t_recall, 2),
            }
            print(f"[recall] total={len(cards)} unique={len(uniq)} "
                  f"elapsed={out['recall']['elapsed_sec']}s")

            # ── 正文抓取（只跑到这里，不做 v7）─────────────────────
            need, reuse = crawler._split_pool_by_bundle_body(uniq)
            print(f"[body] need={len(need)} reuse={len(reuse)}")
            fetcher = HybridBodyFetcher(
                per_note_timeout_sec=crawler._hybrid_body_per_note_timeout_sec(),
                wall_sec=crawler._hybrid_body_wall_sec(),
            )
            t_body = time.monotonic()
            results = await fetcher.fetch_serial(page, need[: args.limit])
            elapsed = round(time.monotonic() - t_body, 2)

            st = fetcher.stats
            out["body"] = {
                "candidates": st.candidates,
                "succeeded": st.succeeded,
                "failed": st.failed,
                "timed_out": st.timed_out,
                "empty_body": st.empty_body,
                "unprocessed": st.unprocessed,
                "wall_budget_hit": st.wall_budget_hit,
                "elapsed_sec": elapsed,
                "wall_sec": st.wall_sec,
            }
            for r in results:
                out["per_note"].append(
                    {
                        "ok": r.ok,
                        "error": r.error,
                        "timed_out": r.timed_out,
                        "content_chars": len(r.raw_content or ""),
                        "title_strategy": r.title_strategy,
                        "metrics_source": r.metrics_source,
                        "body_selector_index": r.body_selector_index,
                        "popup_found": r.popup_found,
                        "elapsed_ms": r.elapsed_ms,
                        "stage_ms": dict(r.stage_ms or {}),
                    }
                )
            print(f"[body] candidates={st.candidates} succeeded={st.succeeded} "
                  f"failed={st.failed} unprocessed={st.unprocessed} elapsed={elapsed}s")
        finally:
            await session.close()

    ts = time.strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.out) if args.out else Path("data/debug") / f"stage3_timing_{ts}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[out] {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
