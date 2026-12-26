"""
生产检索入口门禁测试（Mock 检索，不启动 Playwright/OpenCLI）。

覆盖：crawl_local_site_notes（API/脚本共用生产函数）。
不声称 static HTML 或其它旁路已接入。
"""

from __future__ import annotations

import asyncio
from typing import List

from app.models.schemas import (
    NoteItem,
    ResearchBrief,
    SearchCrawlRequest,
    SearchCrawlResponse,
)
from app.services.intent_analyzer import (
    IntentAnalysisError,
    RetrievalGateError,
    compose_intent_query,
)
from app.services.local_site_crawler_service import crawl_local_site_notes


def _mock_resp(req: SearchCrawlRequest) -> SearchCrawlResponse:
    return SearchCrawlResponse(
        target_count=req.target_count,
        count=1,
        used_keywords=list(req.keywords),
        items=[
            NoteItem(
                title="mock",
                content="mock body",
                likes=1,
                keyword_used=req.keywords[0] if req.keywords else "",
            )
        ],
        research_status="ok",
        research_message="mock",
        evidence_level="sufficient",
        effective_search_keywords=list(req.keywords),
    )


def test_ambiguous_user_query_does_not_call_crawl(monkeypatch=None):
    """歧义输入不得触发真实/Mock 检索函数。"""
    calls: List[SearchCrawlRequest] = []

    async def fake_analyze(user_query: str, **kwargs):
        return ResearchBrief(
            status="needs_clarification",
            clarifying_question="你指的是小说《萨宁》还是其他同名？",
            ambiguity_notes="多义",
            confidence="low",
            need_user_confirm=True,
        )

    async def boom_crawl(req: SearchCrawlRequest):
        calls.append(req)
        return _mock_resp(req)

    # patch analyze_intent used inside resolve
    import app.services.intent_analyzer as ia

    orig = ia.analyze_intent
    ia.analyze_intent = lambda q, **kw: ResearchBrief(
        status="needs_clarification",
        clarifying_question="你指的是小说《萨宁》还是其他同名？",
        ambiguity_notes="多义",
        confidence="low",
        need_user_confirm=True,
    )
    try:
        req = SearchCrawlRequest(
            user_query="萨宁",
            target_count=3,
            budget_tier="fast",
        )

        async def run():
            try:
                await crawl_local_site_notes(req, crawl_fn=boom_crawl)
                raise AssertionError("should gate")
            except RetrievalGateError as e:
                assert e.brief is not None
                assert e.brief.status == "needs_clarification"
                assert calls == []

        asyncio.run(run())
    finally:
        ia.analyze_intent = orig


def test_ready_user_query_calls_mock_with_brief_keywords():
    import app.services.intent_analyzer as ia

    orig = ia.analyze_intent
    ia.analyze_intent = lambda q, **kw: ResearchBrief(
        status="ready",
        subject="小说《萨宁》",
        domain="文学阅读",
        task_goal="搜集读者评价",
        search_keywords=["萨宁 小说", "萨宁 读后感"],
        confidence="high",
        need_user_confirm=False,
    )
    calls: List[SearchCrawlRequest] = []

    async def mock_crawl(req: SearchCrawlRequest):
        calls.append(req)
        return _mock_resp(req)

    try:
        req = SearchCrawlRequest(
            user_query="找小说《萨宁》的读者评价",
            target_count=3,
            budget_tier="fast",
        )

        async def run():
            resp = await crawl_local_site_notes(req, crawl_fn=mock_crawl)
            assert len(calls) == 1
            assert calls[0].keywords == ["萨宁 小说", "萨宁 读后感"]
            assert calls[0].skip_intent_gate is True
            assert resp.research_brief is not None
            assert resp.research_brief.task_goal == "搜集读者评价"
            assert resp.research_brief.subject == "小说《萨宁》"
            assert resp.effective_search_keywords == ["萨宁 小说", "萨宁 读后感"]

        asyncio.run(run())
    finally:
        ia.analyze_intent = orig


def test_invalid_brief_fail_closed():
    calls: List[SearchCrawlRequest] = []

    async def mock_crawl(req: SearchCrawlRequest):
        calls.append(req)
        return _mock_resp(req)

    # 构造会在校验阶段失败的 brief：ready 但无 keywords —— 无法通过 model 构造
    # 改用 needs_clarification 的 confirmed brief 路径
    bad = ResearchBrief(
        status="needs_clarification",
        clarifying_question="请说明具体作品",
    )
    req = SearchCrawlRequest(
        research_brief=bad,
        target_count=2,
        budget_tier="fast",
    )

    async def run():
        try:
            await crawl_local_site_notes(req, crawl_fn=mock_crawl)
            raise AssertionError("should fail")
        except RetrievalGateError:
            assert calls == []

    asyncio.run(run())


def test_clarification_appended_into_new_analysis():
    import app.services.intent_analyzer as ia

    seen = {}

    def fake_analyze(q, **kw):
        seen["q"] = q
        if "用户补充澄清" in q and "小说" in q:
            return ResearchBrief(
                status="ready",
                subject="小说《萨宁》",
                domain="文学阅读",
                task_goal="搜集读者评价",
                search_keywords=["萨宁 小说 评价"],
                confidence="high",
            )
        return ResearchBrief(
            status="needs_clarification",
            clarifying_question="是小说吗？",
            confidence="low",
            need_user_confirm=True,
        )

    orig = ia.analyze_intent
    ia.analyze_intent = fake_analyze
    calls: List[SearchCrawlRequest] = []

    async def mock_crawl(req: SearchCrawlRequest):
        calls.append(req)
        return _mock_resp(req)

    try:
        # 仅歧义
        req1 = SearchCrawlRequest(user_query="萨宁", target_count=2, budget_tier="fast")

        async def run1():
            try:
                await crawl_local_site_notes(req1, crawl_fn=mock_crawl)
            except RetrievalGateError:
                pass
            assert calls == []

        asyncio.run(run1())

        # 澄清后
        req2 = SearchCrawlRequest(
            user_query="萨宁",
            clarification="指阿尔志跋绥夫的小说，想看读者评价",
            target_count=2,
            budget_tier="fast",
        )

        async def run2():
            resp = await crawl_local_site_notes(req2, crawl_fn=mock_crawl)
            assert "用户补充澄清" in seen["q"]
            assert len(calls) == 1
            assert calls[0].keywords == ["萨宁 小说 评价"]
            assert resp.research_brief is not None
            assert resp.research_brief.status == "ready"

        asyncio.run(run2())
    finally:
        ia.analyze_intent = orig


def test_compose_clarification_helper():
    q = compose_intent_query("萨宁", "是小说《萨宁》")
    assert q.startswith("萨宁")
    assert "用户补充澄清" in q
    assert "是小说《萨宁》" in q
    # 元问题 + 真实题材：以补充为主，避免 Brief 写成「了解助手」
    meta = compose_intent_query("你能做什么", "我想做些动漫题材的内容")
    assert meta == "我想做些动漫题材的内容"
    assert "了解助手" not in meta


def test_analyze_intent_endpoint_contract_helpers():
    """澄清接口依赖的纯函数可测（不启 FastAPI）。"""
    composed = compose_intent_query("帮我研究一下这个作品", "作品是《萨宁》")
    assert "帮我研究一下这个作品" in composed
    assert "《萨宁》" in composed


if __name__ == "__main__":
    test_ambiguous_user_query_does_not_call_crawl()
    test_ready_user_query_calls_mock_with_brief_keywords()
    test_invalid_brief_fail_closed()
    test_clarification_appended_into_new_analysis()
    test_compose_clarification_helper()
    test_analyze_intent_endpoint_contract_helpers()
    print("all crawl intent gate tests passed")
