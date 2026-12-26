"""
对照 Playwright vs OpenCLI（Agent-Reach 桌面后端）的召回/详情成本。

用法（项目根目录 + .venv）：

  .\\.venv\\Scripts\\python.exe scripts\\benchmark_recall.py --keyword LOL --limit 8

说明：
- 这是实测脚本，失败会如实记录，不会伪造耗时。
- OpenCLI 需要 Chrome + 扩展会话；Playwright 需要 data/raw/xhs_state.json。
- Agent-Reach CLI 本身若未安装不影响：本脚本直接调 opencli。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.adapters.base import summarize_field_coverage
from app.services.research.adapters.factory import create_recall_adapter


async def run_one(backend: str, keyword: str, limit: int, detail_n: int) -> dict:
    adapter = create_recall_adapter(backend)  # type: ignore[arg-type]
    try:
        search = await adapter.search(keyword, limit=limit)
        coverage = summarize_field_coverage(search.hits)
        detail_rows = []
        comment_rows = []
        for hit in search.hits[:detail_n]:
            ref = hit.url
            detail = await adapter.fetch_note(ref)
            detail_rows.append(detail.to_dict())
            # 评论：优先 note_id，否则 url
            cref = hit.note_id or hit.url
            comments = await adapter.fetch_comments(cref, limit=10)
            comment_rows.append(comments.to_dict())
            await asyncio.sleep(2.0)  # 降频，避免验证码

        return {
            "backend": backend,
            "keyword": keyword,
            "search": {
                "success": search.success,
                "error": search.error,
                "elapsed_ms": round(search.elapsed_ms, 1),
                "hit_count": len(search.hits),
                "field_coverage": coverage,
            },
            "details": detail_rows,
            "comments": comment_rows,
            "detail_success_rate": (
                round(sum(1 for d in detail_rows if d.get("success")) / len(detail_rows), 3)
                if detail_rows
                else None
            ),
            "avg_detail_ms": (
                round(
                    sum(d.get("elapsed_ms") or 0 for d in detail_rows) / len(detail_rows),
                    1,
                )
                if detail_rows
                else None
            ),
            "comment_success_rate": (
                round(
                    sum(1 for c in comment_rows if c.get("success")) / len(comment_rows),
                    3,
                )
                if comment_rows
                else None
            ),
        }
    finally:
        await adapter.aclose()


def print_table(results: list[dict]) -> None:
    print("\n=== Recall Backend Benchmark ===")
    headers = [
        "backend",
        "search_ms",
        "hits",
        "title%",
        "author%",
        "likes%",
        "fav%",
        "cmt%",
        "detail_ok",
        "avg_detail_ms",
        "cmt_ok",
    ]
    print(" | ".join(headers))
    print("-" * 100)
    for r in results:
        s = r["search"]
        cov = s.get("field_coverage") or {}
        row = [
            r["backend"],
            str(s.get("elapsed_ms")),
            str(s.get("hit_count")),
            str(cov.get("title")),
            str(cov.get("author")),
            str(cov.get("likes")),
            str(cov.get("favorites")),
            str(cov.get("comments")),
            str(r.get("detail_success_rate")),
            str(r.get("avg_detail_ms")),
            str(r.get("comment_success_rate")),
        ]
        print(" | ".join(row))
        if not s.get("success"):
            print(f"  !! search error: {s.get('error')}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark recall backends")
    parser.add_argument("--keyword", default="LOL")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--detail-n", type=int, default=2, help="每后端深读几条做详情对照")
    parser.add_argument(
        "--backends",
        default="playwright,opencli",
        help="comma list: playwright,opencli",
    )
    args = parser.parse_args()

    backends = [b.strip() for b in args.backends.split(",") if b.strip()]
    results = []
    for b in backends:
        print(f"\n>> running backend={b} keyword={args.keyword!r} ...")
        results.append(await run_one(b, args.keyword, args.limit, args.detail_n))

    print_table(results)

    out_dir = ROOT / "data" / "raw" / "benchmarks"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"recall_benchmark_{stamp}.json"
    out_path.write_text(
        json.dumps(
            {
                "created_at": stamp,
                "keyword": args.keyword,
                "limit": args.limit,
                "detail_n": args.detail_n,
                "results": results,
                "note": (
                    "Agent-Reach 是接入层；本脚本测的是 opencli/playwright 实际耗时与字段完整率。"
                    "不得把未跑通的结果当成更快。"
                ),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved: {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
