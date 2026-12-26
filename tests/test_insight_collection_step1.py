"""洞察 Step 1：入口发现与方向过滤。不跑真实采集、不调真实 LLM。"""
from __future__ import annotations

import asyncio

from app.models.schemas import ResearchBrief, SearchCrawlRequest, SearchCrawlResponse
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.insight_collection import (
    apply_direction_filter,
    cards_to_note_items,
    finish_insight_response,
    split_recall_cards,
)
from app.services.research.models import CandidateCard


def _card(**kwargs) -> CandidateCard:
    data = {"url": "https://www.xiaohongshu.com/explore/abc", "keyword": "k1"}
    data.update(kwargs)
    return CandidateCard(**data)


def _brief() -> ResearchBrief:
    return ResearchBrief(
        status="ready",
        assistant_reply="ok",
        subject="考研择校",
        task_goal="了解用户怎么选学校",
        search_keywords=["考研择校"],
    )


def _resp() -> SearchCrawlResponse:
    return SearchCrawlResponse(target_count=20, count=0, used_keywords=[], items=[])


def test_split_video_and_invalid_are_separate():
    cards = [
        _card(url="", title="空"),
        _card(url="https://xhs/n1", title="图文", is_video=False),
        _card(url="https://xhs/v1", title="视频", is_video=True),
        _card(url="https://xhs/n1", title="重复"),
    ]
    pending, disc = split_recall_cards(cards)
    assert [c.url for c in pending] == ["https://xhs/n1"]
    assert disc.video == 1
    assert disc.invalid == 1
    assert disc.duplicate == 1
    assert disc.excluded == 0


def test_empty_title_kept_without_llm():
    called = []

    def invoke(_vars):
        called.append(_vars)
        return {"decision": "exclude", "reason": "should_not_run"}

    pending = [_card(url="https://xhs/n2", title="  ")]
    disc = apply_direction_filter(pending, _brief(), invoke_fn=invoke)
    assert called == []
    assert len(disc.kept) == 1
    assert disc.kept_uncertain == 1
    assert disc.excluded == 0


def test_exclude_off_topic_keep_rest_and_uncertain_on_failure():
    def invoke(vars_):
        title = vars_["title"]
        assert "list_likes" not in vars_
        assert "likes" not in vars_
        if "广告" in title:
            return {"decision": "exclude", "reason": "ad"}
        if "崩了" in title:
            raise RuntimeError("boom")
        return {"decision": "keep", "reason": "on_topic"}

    pending = [
        _card(url="https://xhs/a", title="广告买课"),
        _card(url="https://xhs/b", title="我怎么选学校"),
        _card(url="https://xhs/c", title="崩了"),
    ]
    disc = apply_direction_filter(pending, _brief(), invoke_fn=invoke)
    assert [c.url for c in disc.kept] == ["https://xhs/b", "https://xhs/c"]
    assert disc.excluded == 1
    assert disc.kept_uncertain == 1
    assert disc.filter_failed_kept == 1


def test_kept_cards_not_capped_at_20_and_not_sorted():
    cards = [
        _card(url=f"https://xhs/{i}", title=f"t{i}", list_likes=i, keyword="k")
        for i in range(25)
    ]
    items = cards_to_note_items(cards)
    assert len(items) == 25
    assert [it.likes for it in items] == list(range(25))
    assert all(it.content == "" for it in items)


def test_finish_response_writes_entry_obs_not_top20():
    crawler = XHSCrawler(
        SearchCrawlRequest(
            keywords=["k1"],
            skip_intent_gate=True,
            research_path="insight",
            target_count=20,
        )
    )
    kept = [
        _card(url=f"https://xhs/{i}", title=f"t{i}", list_likes=1)
        for i in range(22)
    ]
    from app.services.research.insight_collection import InsightDiscovery

    disc = InsightDiscovery(kept=list(kept), video=3, invalid=1, excluded=2)
    resp = finish_insight_response(crawler, kept, disc)
    assert resp.count == 22
    assert len(resp.items) == 22
    obs = (resp.budget_used or {})["insight_entry"]
    assert obs["video"] == 3
    assert obs["invalid"] == 1
    assert obs["excluded"] == 2
    assert obs["kept"] == 22
    assert obs["truncated_to_top20"] is False
    assert obs["body_prefetched"] is False


def test_creation_crawl_still_hybrid(monkeypatch):
    called = []

    async def fake_hybrid(self):
        called.append("hybrid")
        return _resp()

    async def fake_insight(_crawler):
        called.append("insight")
        return _resp()

    monkeypatch.setattr(XHSCrawler, "_apply_intent_gate", lambda self: None)
    monkeypatch.setattr(XHSCrawler, "_crawl_hybrid", fake_hybrid)
    monkeypatch.setattr(
        "app.services.research.insight_collection.crawl_insight", fake_insight
    )
    crawler = XHSCrawler(
        SearchCrawlRequest(keywords=["a"], skip_intent_gate=True, research_path="creation")
    )
    asyncio.run(crawler.crawl())
    assert called == ["hybrid"]


def test_insight_crawl_does_not_enter_hybrid(monkeypatch):
    called = []

    async def fake_hybrid(self):
        called.append("hybrid")
        return _resp()

    async def fake_opencli(self):
        called.append("opencli")
        return _resp()

    async def fake_pw(self):
        called.append("playwright")
        return _resp()

    async def fake_insight(_crawler):
        called.append("insight")
        return SearchCrawlResponse(
            target_count=20, count=3, used_keywords=["a"], items=[]
        )

    monkeypatch.setattr(XHSCrawler, "_apply_intent_gate", lambda self: None)
    monkeypatch.setattr(XHSCrawler, "_crawl_hybrid", fake_hybrid)
    monkeypatch.setattr(XHSCrawler, "_crawl_opencli", fake_opencli)
    monkeypatch.setattr(XHSCrawler, "_crawl_playwright", fake_pw)
    monkeypatch.setattr(
        "app.services.research.insight_collection.crawl_insight", fake_insight
    )
    crawler = XHSCrawler(
        SearchCrawlRequest(keywords=["a"], skip_intent_gate=True, research_path="insight")
    )
    resp = asyncio.run(crawler.crawl())
    assert called == ["insight"]
    assert resp.count == 3
