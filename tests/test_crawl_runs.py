"""
后台检索任务（Mock）：门禁、状态流转、结果落盘、重启 interrupted。
不启动 Playwright / OpenCLI / 真实小红书采集。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from app.models.schemas import (
    NoteItem,
    ResearchBrief,
    SearchCrawlRequest,
    SearchCrawlResponse,
)
from app.services.intent_analyzer import IntentAnalysisError
from app.services.research import run_executor, run_store
from app.services.research.run_executor import (
    ClarificationRequired,
    prepare_gated_request,
    submit_crawl_run,
)
from app.services.research.run_store import (
    load_result,
    load_run,
    mark_stale_runs_interrupted,
)


def _ready_brief(**kwargs) -> ResearchBrief:
    base = dict(
        status="ready",
        subject="小说萨宁",
        task_goal="读者评价调研",
        domain="文学",
        search_keywords=["萨宁 读者评价", "萨宁 书评"],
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
        items=[
            NoteItem(
                title="mock note",
                content="body",
                likes=10,
                url="https://www.xiaohongshu.com/explore/abc123000000000000000001",
                keyword_used=req.keywords[0] if req.keywords else "",
            )
        ],
        research_status="ok",
        research_message="mock ok",
        evidence_level="sufficient",
        recalled=5,
        preranked=2,
        deep_fetched=1,
        research_brief=req.research_brief,
        effective_search_keywords=list(req.keywords),
    )


async def _wait_terminal(run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = load_run(run_id)
        if rec and rec.get("status") not in ("queued", "running"):
            return rec
        await asyncio.sleep(0.05)
    raise TimeoutError(f"run {run_id} not terminal: {load_run(run_id)}")


def test_prepare_gated_skips_clarification(monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    import app.services.intent_analyzer as ia

    calls = {"n": 0}

    def fake_analyze(q, **kw):
        calls["n"] += 1
        return ResearchBrief(
            status="needs_clarification",
            clarifying_question="你指哪一个萨宁？",
            ambiguity_notes="多义",
            confidence="low",
            need_user_confirm=True,
        )

    monkeypatch.setattr(ia, "analyze_intent", fake_analyze)
    req = SearchCrawlRequest(user_query="萨宁", target_count=3, budget_tier="fast")
    try:
        prepare_gated_request(req)
        assert False, "expected ClarificationRequired"
    except ClarificationRequired as e:
        assert e.brief is not None
        assert e.brief.status == "needs_clarification"
    assert calls["n"] == 1


def test_submit_run_completes_with_mock(monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    import app.services.intent_analyzer as ia

    analyze_calls = {"n": 0}

    def fake_analyze(q, **kw):
        analyze_calls["n"] += 1
        return _ready_brief()

    monkeypatch.setattr(ia, "analyze_intent", fake_analyze)

    crawl_calls = {"n": 0}

    async def mock_crawl(req: SearchCrawlRequest):
        crawl_calls["n"] += 1
        assert req.skip_intent_gate is True
        assert req.research_brief is not None
        assert req.research_brief.status == "ready"
        assert req.keywords  # applied from brief
        return _mock_resp(req)

    async def _run():
        req = SearchCrawlRequest(
            user_query="我想了解小说萨宁的读者评价",
            target_count=3,
            budget_tier="fast",
        )
        record = submit_crawl_run(req, crawl_fn=mock_crawl)
        assert record["run_id"]
        assert record["status"] == "queued"
        # 创建响应不应阻塞到采集结束：此时可能仍 queued/running
        mid = load_run(record["run_id"])
        assert mid is not None
        final = await _wait_terminal(record["run_id"])
        assert final["status"] == "succeeded"
        assert final["stage"] == "done"
        assert final["result_available"] is True
        result = load_result(record["run_id"])
        assert result and result["count"] == 1
        assert analyze_calls["n"] == 1  # 仅提交时一次，后台不再分析
        assert crawl_calls["n"] == 1

    asyncio.run(_run())


def test_submit_keywords_no_llm(monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    import app.services.intent_analyzer as ia

    def boom(*a, **k):
        raise AssertionError("keywords 路径不应调用 analyze_intent")

    monkeypatch.setattr(ia, "analyze_intent", boom)

    async def mock_crawl(req: SearchCrawlRequest):
        assert req.skip_intent_gate is True
        return _mock_resp(req)

    async def _run():
        req = SearchCrawlRequest(
            keywords=["招聘主播"],
            target_count=2,
            budget_tier="fast",
        )
        record = submit_crawl_run(req, crawl_fn=mock_crawl)
        final = await _wait_terminal(record["run_id"])
        assert final["status"] == "succeeded"

    asyncio.run(_run())


def test_background_failure_persists(monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    import app.services.intent_analyzer as ia

    monkeypatch.setattr(ia, "analyze_intent", lambda q, **kw: _ready_brief())

    async def boom_crawl(req: SearchCrawlRequest):
        raise RuntimeError("mock crawl exploded")

    async def _run():
        req = SearchCrawlRequest(
            user_query="明确的长任务描述用于测试失败落盘",
            target_count=2,
            budget_tier="fast",
        )
        record = submit_crawl_run(req, crawl_fn=boom_crawl)
        final = await _wait_terminal(record["run_id"])
        assert final["status"] == "failed"
        assert "exploded" in (final.get("error") or "")

    asyncio.run(_run())


def test_mark_stale_runs_interrupted(monkeypatch, tmp_path):
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    rid = run_store.new_run_id()
    run_store.create_run_record(
        run_id=rid,
        request_payload={"keywords": ["x"]},
        effective_keywords=["x"],
    )
    run_store.update_run(rid, status="running", stage="deep_fetch", started_at=run_store._utc_now())
    touched = mark_stale_runs_interrupted("test restart")
    assert rid in touched
    rec = load_run(rid)
    assert rec["status"] == "interrupted"
    assert "restart" in (rec.get("error") or "")


def test_underlying_crawl_service_still_importable():
    """底层采集服务必须保留（测试直接调用它，且它是 /previews → /runs 链路下的采集实现）。

    ⚠️ 2026-12-06：旧的 `POST /local-crawl/search` 路由已随旧版「自动化全流程」删除，
       但**底层服务 `crawl_local_site_notes()` 一律保留** —— 不要因为删了一个 API 就重构采集服务。
    """
    from app.services.local_site_crawler_service import crawl_local_site_notes

    assert callable(crawl_local_site_notes)
