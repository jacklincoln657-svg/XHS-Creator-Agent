# -*- coding: utf-8 -*-
"""Batch1：Direct 独立任务 / 意图确认 / 材料隔离 / 确认后开搜（无 REAL_CRAWL / LIVE_LLM）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import ResearchBrief
from app.services.direct import task_service as dts
from app.services.direct.task_store import (
    MAX_AGENT_CLARIFY_ROUNDS,
    load_task,
    save_task,
)
from app.services.research.run_executor import ClarificationRequired
from app.services.research.preview_store import PreviewError


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


def _ready_brief(**kwargs) -> ResearchBrief:
    data = {
        "status": "ready",
        "assistant_reply": "将围绕该主题检索相关讨论。",
        "subject": "郴州旅游",
        "domain": "旅游",
        "task_goal": "分享类游记",
        "content_angle": "",
        "search_keywords": ["郴州旅游", "郴州景点"],
        "exclude_terms": ["无关城市"],
        "clarifying_question": "",
    }
    data.update(kwargs)
    return ResearchBrief.model_validate(data)


def _clarify_brief(**kwargs) -> ResearchBrief:
    data = {
        "status": "needs_clarification",
        "assistant_reply": "你说的萨宁具体指哪一部作品？",
        "subject": "待确认",
        "domain": "",
        "task_goal": "想写相关内容",
        "content_angle": "",
        "search_keywords": [],
        "exclude_terms": [],
        "clarifying_question": "萨宁是指小说还是游戏角色？",
    }
    data.update(kwargs)
    return ResearchBrief.model_validate(data)


def _fake_preview(brief: ResearchBrief, preview_id: str = "prev_aaa") -> dict:
    return {
        "preview_id": preview_id,
        "status": "pending",
        "scope_fingerprint": "fp_" + preview_id,
        "composed_query": "主题：郴州旅游",
        "research_brief": brief.model_dump(mode="json"),
        "effective_keywords": list(brief.search_keywords or []),
    }


def test_new_task_gets_independent_id(tasks_dir):
    a = dts.create_direct_task(subject="主题A", user_goal="分享")
    b = dts.create_direct_task(subject="主题B", user_goal="分享")
    assert a["task_id"] != b["task_id"]
    assert a["task_id"].startswith("dt_")
    assert a["preview_id"] is None and a["run_id"] is None
    assert b["preview_id"] is None and b["run_id"] is None
    assert a["stage"] == "idle"


def test_new_task_does_not_inherit_old_preview_run(tasks_dir, monkeypatch):
    created = dts.create_direct_task(subject="旧任务", user_goal="x")
    rec = load_task(created["task_id"])
    assert rec is not None
    rec["preview_id"] = "old_preview"
    rec["run_id"] = "old_run"
    rec["stage"] = "plan_ready"
    save_task(rec)

    def fake_preview(_req):
        return _fake_preview(_ready_brief(), preview_id="new_preview")

    monkeypatch.setattr(dts, "create_research_preview", fake_preview)
    # 同一 task 重新分析应断开旧绑定
    out = dts.analyze_direct_task(created["task_id"])
    assert out["preview_id"] == "new_preview"
    assert out["run_id"] is None
    assert out["stage"] == "plan_ready"

    # 新建另一任务绝不带旧 id
    other = dts.create_and_analyze(subject="新主题", user_goal="分享")
    assert other["task_id"] != created["task_id"]
    assert other["preview_id"] == "new_preview"  # mock 固定 id，但 run 仍空
    assert other["run_id"] is None


def test_needs_clarification_cannot_start_crawl(tasks_dir, monkeypatch):
    def fake_preview(_req):
        raise ClarificationRequired("need more", brief=_clarify_brief())

    monkeypatch.setattr(dts, "create_research_preview", fake_preview)
    task = dts.create_and_analyze(subject="萨宁", user_goal="介绍")
    assert task["stage"] == "needs_clarification"
    assert task["preview_id"] is None

    with pytest.raises(dts.DirectTaskError) as ei:
        dts.confirm_plan_and_start_crawl(task["task_id"])
    assert ei.value.code == "needs_clarification"


def test_unconfirmed_plan_cannot_start_crawl(tasks_dir):
    task = dts.create_direct_task(subject="郴州", user_goal="分享")
    with pytest.raises(dts.DirectTaskError) as ei:
        dts.confirm_plan_and_start_crawl(task["task_id"])
    assert ei.value.code == "invalid_stage"


def test_clarify_then_reanalyze_to_plan_ready(tasks_dir, monkeypatch):
    calls = {"n": 0}

    def fake_preview(req):
        calls["n"] += 1
        # 首轮无 clarification / 对话短 → 澄清；其后 ready
        clar = (getattr(req, "clarification", None) or "").strip()
        ctx = (getattr(req, "conversation_context", None) or "")
        if calls["n"] == 1 and not clar:
            raise ClarificationRequired("need", brief=_clarify_brief())
        assert clar or "user:" in ctx
        return _fake_preview(_ready_brief(subject="萨宁（小说）"), preview_id="prev_ok")

    monkeypatch.setattr(dts, "create_research_preview", fake_preview)
    task = dts.create_and_analyze(subject="萨宁", user_goal="人物介绍")
    assert task["stage"] == "needs_clarification"
    out = dts.analyze_direct_task(task["task_id"], clarification="指阿尔志跋绥夫的小说《萨宁》")
    assert out["stage"] == "plan_ready"
    assert out["preview_id"] == "prev_ok"


def test_foreign_preview_cannot_confirm(tasks_dir, monkeypatch):
    monkeypatch.setattr(
        dts,
        "create_research_preview",
        lambda _req: _fake_preview(_ready_brief(), preview_id="mine"),
    )
    task = dts.create_and_analyze(subject="郴州旅游", user_goal="分享")
    assert task["preview_id"] == "mine"

    with pytest.raises(dts.DirectTaskError) as ei:
        dts.confirm_plan_and_start_crawl(task["task_id"], preview_id="someone_else")
    assert ei.value.code == "preview_task_mismatch"
    # 仍未启动
    again = dts.get_direct_task(task["task_id"])
    assert again["run_id"] is None
    assert again["stage"] == "plan_ready"


def test_not_ready_preview_cannot_start(tasks_dir):
    task = dts.create_direct_task(subject="郴州", user_goal="分享")
    rec = load_task(task["task_id"])
    assert rec is not None
    rec["stage"] = "plan_ready"
    rec["preview_id"] = "p1"
    rec["scope_fingerprint"] = "fp1"
    rec["research_brief"] = _clarify_brief().model_dump(mode="json")
    save_task(rec)

    with pytest.raises(dts.DirectTaskError) as ei:
        dts.confirm_plan_and_start_crawl(task["task_id"])
    assert ei.value.code == "preview_not_ready"


def test_confirm_starts_crawl_and_binds_run(tasks_dir, monkeypatch):
    monkeypatch.setattr(
        dts,
        "create_research_preview",
        lambda _req: _fake_preview(_ready_brief(), preview_id="prev_bind"),
    )

    def fake_submit(preview_id, *, scope_fingerprint, crawl_fn=None):
        assert preview_id == "prev_bind"
        assert scope_fingerprint == "fp_prev_bind"
        return {"run_id": "run_abc123", "status": "queued", "stage": "queued"}

    monkeypatch.setattr(dts, "submit_crawl_run_from_preview", fake_submit)
    task = dts.create_and_analyze(subject="郴州旅游", user_goal="分享")
    out = dts.confirm_plan_and_start_crawl(task["task_id"])
    assert out["stage"] == "crawling"
    assert out["run_id"] == "run_abc123"
    assert out["preview_id"] == "prev_bind"


def test_start_failure_goes_failed_not_theme_only(tasks_dir, monkeypatch):
    monkeypatch.setattr(
        dts,
        "create_research_preview",
        lambda _req: _fake_preview(_ready_brief(), preview_id="prev_fail"),
    )

    def boom(*_a, **_k):
        raise PreviewError("preview_expired", "预览已过期")

    monkeypatch.setattr(dts, "submit_crawl_run_from_preview", boom)
    task = dts.create_and_analyze(subject="郴州", user_goal="分享")
    with pytest.raises(dts.DirectTaskError) as ei:
        dts.confirm_plan_and_start_crawl(task["task_id"])
    assert ei.value.code == "preview_expired"
    failed = dts.get_direct_task(task["task_id"])
    assert failed["stage"] == "failed"
    assert failed["run_id"] is None
    assert "theme_only" not in (failed.get("error") or "").lower()


def test_api_create_analyze_confirm_flow(tasks_dir, monkeypatch):
    monkeypatch.setattr(
        dts,
        "create_research_preview",
        lambda _req: _fake_preview(_ready_brief(), preview_id="api_prev"),
    )
    monkeypatch.setattr(
        dts,
        "submit_crawl_run_from_preview",
        lambda *_a, **_k: {"run_id": "api_run", "status": "queued"},
    )
    client = TestClient(app)
    r = client.post(
        "/direct/tasks",
        json={"subject": "郴州旅游", "user_goal": "分享类", "analyze_now": True},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["task_id"].startswith("dt_")
    assert body["stage"] == "plan_ready"
    assert body["preview_id"] == "api_prev"

    r2 = client.post(f"/direct/tasks/{body['task_id']}/confirm-plan", json={})
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert body2["stage"] == "crawling"
    assert body2["run_id"] == "api_run"

    # 不属于本 task 的 preview
    r3 = client.post(
        f"/direct/tasks/{body['task_id']}/confirm-plan",
        json={"preview_id": "other"},
    )
    # 已是 crawling，invalid_stage
    assert r3.status_code == 400


def test_api_foreign_preview_rejected_while_plan_ready(tasks_dir, monkeypatch):
    monkeypatch.setattr(
        dts,
        "create_research_preview",
        lambda _req: _fake_preview(_ready_brief(), preview_id="only_mine"),
    )
    client = TestClient(app)
    body = client.post(
        "/direct/tasks",
        json={"subject": "主题", "user_goal": "目标", "analyze_now": True},
    ).json()
    bad = client.post(
        f"/direct/tasks/{body['task_id']}/confirm-plan",
        json={"preview_id": "not_mine"},
    )
    assert bad.status_code == 400
    detail = bad.json()["detail"]
    assert detail["error"] == "preview_task_mismatch"


def test_direct_html_does_not_use_crawl_result_for_materials():
    from pathlib import Path

    html = (
        Path(__file__).resolve().parents[1] / "static" / "generate.html"
    ).read_text(encoding="utf-8")
    assert "if (isDirect) return false" in html
    assert "/direct/tasks" in html
    assert "将<strong>复用</strong>本机" not in html or "Direct Batch1" in html
    # Direct 路径提示不再鼓吹复用
    assert "不会</strong>复用本机旧采集缓存" in html or "不会复用本机旧采集缓存" in html


def test_module2_routes_untouched_by_direct_import():
    """回归：挂载 Direct 路由后模块二关键路径仍可导入。"""
    from app.api import routes_research_session
    from app.services.research import session_store, handoff_store

    assert routes_research_session.router is not None
    assert session_store is not None
    assert handoff_store is not None
