"""研究方向预览 → 确认创建任务（Mock，不调真实 LLM / 爬虫）。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from app.models.schemas import NoteItem, ResearchBrief, SearchCrawlRequest, SearchCrawlResponse
import app.services.intent_analyzer as ia
from app.services.research import preview_store, run_store
from app.services.research.preview_store import PreviewError, scope_fingerprint
from app.services.research.run_executor import (
    ClarificationRequired,
    create_research_preview,
    submit_crawl_run_from_preview,
)


def _ready_brief(**kwargs) -> ResearchBrief:
    base = dict(
        status="ready",
        subject="职场跳槽时机",
        domain="职场成长",
        task_goal="搜集讨论与建议",
        content_angle="踩坑与决策",
        search_keywords=["职场新人 跳槽时机", "跳槽 避坑"],
        confidence="high",
        need_user_confirm=False,
    )
    base.update(kwargs)
    return ResearchBrief(**base)


def _mock_resp(req: SearchCrawlRequest) -> SearchCrawlResponse:
    return SearchCrawlResponse(
        target_count=req.target_count,
        count=1,
        used_keywords=list(req.keywords),
        items=[NoteItem(title="m", content="b", likes=1)],
        research_status="ok",
        research_message="mock",
        evidence_level="sufficient",
        research_brief=req.research_brief,
        effective_search_keywords=list(req.keywords),
    )


async def _wait_terminal(run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = run_store.load_run(run_id)
        if rec and rec.get("status") not in ("queued", "running"):
            return rec
        await asyncio.sleep(0.05)
    raise TimeoutError(run_id)


def test_preview_then_confirm_analyzes_once(monkeypatch, tmp_path):
    monkeypatch.setattr(preview_store, "PREVIEWS_DIR", tmp_path / "previews")
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    calls = {"n": 0}

    def fake_analyze(q, **kw):
        calls["n"] += 1
        return _ready_brief()

    monkeypatch.setattr(ia, "analyze_intent", fake_analyze)

    req = SearchCrawlRequest(
        user_query="我想了解职场新人跳槽时机的讨论",
        target_count=3,
        budget_tier="fast",
    )
    preview = create_research_preview(req)
    assert preview["preview_id"]
    assert preview["status"] == "pending"
    assert calls["n"] == 1
    assert (tmp_path / "previews" / f"{preview['preview_id']}.json").exists()

    async def mock_crawl(r: SearchCrawlRequest):
        assert r.skip_intent_gate is True
        return _mock_resp(r)

    async def _run():
        record = submit_crawl_run_from_preview(
            preview["preview_id"],
            scope_fingerprint=preview["scope_fingerprint"],
            crawl_fn=mock_crawl,
        )
        final = await _wait_terminal(record["run_id"])
        assert final["status"] == "succeeded"
        assert calls["n"] == 1  # 确认路径不再分析

    asyncio.run(_run())


def test_preview_rejects_scope_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(preview_store, "PREVIEWS_DIR", tmp_path / "previews")
    monkeypatch.setattr(ia, "analyze_intent", lambda q, **kw: _ready_brief())

    req = SearchCrawlRequest(user_query="原始明确研究任务描述AAA", target_count=2)
    preview = create_research_preview(req)
    try:
        submit_crawl_run_from_preview(
            preview["preview_id"],
            scope_fingerprint="deadbeef" * 8,
        )
        assert False, "expected PreviewError"
    except PreviewError as e:
        assert e.code == "preview_scope_mismatch"


def test_preview_one_shot(monkeypatch, tmp_path):
    monkeypatch.setattr(preview_store, "PREVIEWS_DIR", tmp_path / "previews")
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(ia, "analyze_intent", lambda q, **kw: _ready_brief())

    req = SearchCrawlRequest(user_query="一次性预览消费测试任务", target_count=2)
    preview = create_research_preview(req)
    fp = preview["scope_fingerprint"]

    async def mock_crawl(r: SearchCrawlRequest):
        return _mock_resp(r)

    async def _run():
        submit_crawl_run_from_preview(
            preview["preview_id"], scope_fingerprint=fp, crawl_fn=mock_crawl
        )
        try:
            submit_crawl_run_from_preview(
                preview["preview_id"], scope_fingerprint=fp, crawl_fn=mock_crawl
            )
            assert False, "second consume should fail"
        except PreviewError as e:
            assert e.code == "preview_consumed"

    asyncio.run(_run())


def test_preview_clarification_does_not_create(monkeypatch, tmp_path):
    monkeypatch.setattr(preview_store, "PREVIEWS_DIR", tmp_path / "previews")
    monkeypatch.setattr(
        ia,
        "analyze_intent",
        lambda q, **kw: ResearchBrief(
            status="needs_clarification",
            clarifying_question="你指哪一个？",
            ambiguity_notes="多义",
            confidence="low",
            need_user_confirm=True,
        ),
    )
    before = list((tmp_path / "previews").glob("*.json")) if (tmp_path / "previews").exists() else []
    try:
        create_research_preview(SearchCrawlRequest(user_query="萨宁", target_count=1))
        assert False
    except ClarificationRequired:
        pass
    after = list((tmp_path / "previews").glob("*.json")) if (tmp_path / "previews").exists() else []
    assert len(after) == len(before)


def test_keywords_preview_no_llm(monkeypatch, tmp_path):
    monkeypatch.setattr(preview_store, "PREVIEWS_DIR", tmp_path / "previews")

    def boom(*a, **k):
        raise AssertionError("keywords preview must not call analyze_intent")

    monkeypatch.setattr(ia, "analyze_intent", boom)
    req = SearchCrawlRequest(keywords=["跳槽时机", "职场避坑"], target_count=2)
    preview = create_research_preview(req)
    assert preview["effective_keywords"]
    assert scope_fingerprint(req) == preview["scope_fingerprint"]
