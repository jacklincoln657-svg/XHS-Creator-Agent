"""采集档位（crawl_depth）定向测试。

覆盖 plan 阶段一的 6 项验收：
1. quick ⇒ _candidate_pool_target == 48；standard/缺省 ⇒ 0（走默认 A6_POOL_TARGET=90）
2. 候选池配额均分：quick ⇒ [16,16,16]；standard ⇒ [30,30,30]
3. 正文墙钟按档位：quick ⇒ 300.0；standard/缺省 ⇒ 400.0
4. scope_fingerprint 随 crawl_depth 变化；不传时统一按 standard
5. CrawlRunCreateRequest 重建的 scope_req 带 crawl_depth ⇒ 指纹一致（不 400）
6. 旧调用方（不传 crawl_depth）默认值不变：池 90 / target_count 20
"""

from __future__ import annotations

import pytest

from app.api.routes_local_site_crawler import create_crawl_run
from app.models.schemas import CrawlRunCreateRequest, SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.preview_store import scope_fingerprint


def _crawler(depth: str | None) -> XHSCrawler:
    kwargs = {"skip_intent_gate": True}
    if depth is not None:
        kwargs["crawl_depth"] = depth
    return XHSCrawler(SearchCrawlRequest(**kwargs))


# ── 1. 候选池 ────────────────────────────────────────────────────────────


def test_quick_depth_sets_pool_target_48():
    assert _crawler("quick")._candidate_pool_target == 48


def test_standard_and_missing_depth_use_default_pool():
    # 0 = 走默认常量 A6_POOL_TARGET(=90)，保持既有 fallback 语义
    assert _crawler("standard")._candidate_pool_target == 0
    assert _crawler(None)._candidate_pool_target == 0


# ── 2. 配额均分 ──────────────────────────────────────────────────────────


def test_pool_quota_plan_by_depth():
    assert _crawler("quick")._pool_quota_plan(3) == [16, 16, 16]
    assert _crawler("standard")._pool_quota_plan(3) == [30, 30, 30]


# ── 3. 正文墙钟 ──────────────────────────────────────────────────────────


def test_body_wall_sec_by_depth():
    assert _crawler("quick")._hybrid_body_wall_sec() == 300.0
    assert _crawler("standard")._hybrid_body_wall_sec() == 400.0
    # 缺省 ⇒ 标准档
    assert _crawler(None)._hybrid_body_wall_sec() == 400.0


def test_default_body_wall_sec_constant_unchanged():
    """采集器默认常量必须保持 300 —— 探针等旧调用行为不变。"""
    from app.services.research.hybrid_body_fetcher import DEFAULT_BODY_WALL_SEC

    assert DEFAULT_BODY_WALL_SEC == 300


# ── 4. 指纹 ──────────────────────────────────────────────────────────────


def test_fingerprint_changes_with_depth():
    quick = scope_fingerprint(SearchCrawlRequest(crawl_depth="quick", skip_intent_gate=True))
    standard = scope_fingerprint(
        SearchCrawlRequest(crawl_depth="standard", skip_intent_gate=True)
    )
    assert quick != standard


def test_fingerprint_missing_depth_equals_standard():
    missing = scope_fingerprint(SearchCrawlRequest(skip_intent_gate=True))
    standard = scope_fingerprint(
        SearchCrawlRequest(crawl_depth="standard", skip_intent_gate=True)
    )
    assert missing == standard


# ── 5. 路由重建：scope_req 必须带 crawl_depth ───────────────────────────


def test_run_create_request_carries_depth():
    assert CrawlRunCreateRequest(preview_id="p").crawl_depth == "standard"
    assert CrawlRunCreateRequest(preview_id="p", crawl_depth="quick").crawl_depth == "quick"


def test_route_scope_req_rebuild_matches_preview_fingerprint(monkeypatch):
    """预览用 quick 建的指纹，用 quick 提交必须能通过（否则 400）。

    ⚠️ 这条覆盖「路由重建 scope_req 时漏带 crawl_depth」的真实缺陷。
    """
    captured = {}

    def fake_submit(preview_id, *, scope_fingerprint, **kw):
        captured["fp"] = scope_fingerprint
        return {
            "run_id": "r1",
            "status": "queued",
            "stage": "queued",
            "research_brief": None,
            "effective_keywords": [],
        }

    monkeypatch.setattr(
        "app.api.routes_local_site_crawler.submit_crawl_run_from_preview", fake_submit
    )

    req = CrawlRunCreateRequest(
        preview_id="p",
        user_query="我想了解职场新人跳槽时机的讨论",
        target_count=12,
        crawl_depth="quick",
    )
    import asyncio

    asyncio.run(create_crawl_run(req))

    expected = scope_fingerprint(
        SearchCrawlRequest(
            user_query=req.user_query,
            keywords=list(req.keywords or []),
            topic_words=list(req.topic_words or []),
            min_comments=req.min_comments,
            min_likes=req.min_likes,
            min_favorites=req.min_favorites,
            target_count=req.target_count,
            budget_tier=req.budget_tier,
            crawl_depth=req.crawl_depth,
            recall_backend=req.recall_backend,
            account_id=req.account_id,
            skip_intent_gate=True,
        )
    )
    assert captured["fp"] == expected


# ── 6. 旧调用方默认值不变 ────────────────────────────────────────────────


def test_legacy_request_defaults_unchanged():
    req = SearchCrawlRequest(skip_intent_gate=True)
    assert req.crawl_depth == "standard"
    assert req.target_count == 20
    assert req.budget_tier == "standard"
    assert req.recall_backend == "hybrid"


def test_invalid_depth_falls_back_to_standard():
    """非法档位（绕过 schema 直接构造）⇒ 回落 standard，不抛异常。"""
    crawler = XHSCrawler(SearchCrawlRequest(skip_intent_gate=True))
    crawler._crawl_depth = "bogus"
    assert crawler._hybrid_body_wall_sec() == 400.0
