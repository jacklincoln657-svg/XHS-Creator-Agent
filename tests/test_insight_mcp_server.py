"""insight_mcp_server：只读工具应对齐现有洞察 HTTP API（ASGI，不启真实采集）。

项目无 pytest-asyncio，统一用 asyncio.run。
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
from httpx import ASGITransport

from app.main import app
from app.services.research import session_store


def _run(coro):
    return asyncio.run(coro)


async def _with_asgi(fn):
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await fn(client)


def _patch_api_get_to_asgi(asgi_client):
    from insight_mcp_server import api_get

    async def _bound(path, *, params=None, client=None):
        return await api_get(path, params=params, client=asgi_client)

    return patch("insight_mcp_server.api_get", side_effect=_bound)


def test_api_get_list_insight_history_shape():
    from insight_mcp_server import api_get

    async def body(client):
        data = await api_get(
            "/research-sessions/insight-history",
            params={"limit": 5},
            client=client,
        )
        assert isinstance(data, list)
        for row in data:
            assert "research_session_id" in row
            assert "has_report" in row

    _run(_with_asgi(body))


def test_list_insight_sessions_tool_ok():
    from insight_mcp_server import list_insight_sessions

    async def body(client):
        with _patch_api_get_to_asgi(client):
            out = await list_insight_sessions(limit=5, has_report_only=False)
        assert out["ok"] is True
        assert "sessions" in out
        assert out["count"] == len(out["sessions"])
        assert out["has_report_only"] is False
        for row in out["sessions"]:
            assert "goal_summary" in row

    _run(_with_asgi(body))


def test_list_insight_sessions_has_report_only_default(tmp_path, monkeypatch):
    from insight_mcp_server import list_insight_sessions

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    session_store.SESSIONS_DIR.mkdir(parents=True)
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", runs_root)

    empty_sid = "e" * 32
    session_store.save_session(
        {
            "research_session_id": empty_sid,
            "research_path": "insight",
            "user_goal_raw": "空会话没有报告",
            "stage": "created",
            "messages": [],
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        }
    )

    ready_sid = "f" * 32
    run_id = "run_list_ready"
    (runs_root / run_id).mkdir(parents=True)
    (runs_root / run_id / "report_layer.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "opening": "",
                "summary": "有报告",
                "creator_advice": [],
                "sections": [],
                "limitations": [],
                "open_questions": [],
                "warnings": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    session_store.save_session(
        {
            "research_session_id": ready_sid,
            "research_path": "insight",
            "user_goal_raw": "很长的目标描述用来测试摘要截断是否生效以及列表是否可读",
            "stage": "evidence_ready",
            "report_run_id": run_id,
            "run_ids": [run_id],
            "messages": [],
            "created_at": "2026-01-02T00:00:00",
            "updated_at": "2026-01-02T00:00:00",
        }
    )

    async def body(client):
        with _patch_api_get_to_asgi(client):
            out = await list_insight_sessions(limit=50)
        assert out["ok"] is True
        assert out["has_report_only"] is True
        assert all(s.get("has_report") for s in out["sessions"])
        ready = next(s for s in out["sessions"] if s["research_session_id"] == ready_sid)
        assert "goal_summary" in ready
        assert len(ready["goal_summary"]) <= 48
        assert empty_sid not in {s["research_session_id"] for s in out["sessions"]}

    _run(_with_asgi(body))


def test_ping_insight_api_ok():
    from insight_mcp_server import ping_insight_api

    async def body(client):
        with _patch_api_get_to_asgi(client):
            out = await ping_insight_api()
        assert out["ok"] is True
        assert "hint" in out

    _run(_with_asgi(body))


def test_ping_insight_api_unreachable():
    from insight_mcp_server import ping_insight_api

    async def boom(*_a, **_k):
        raise httpx.ConnectError("connection refused")

    with patch("insight_mcp_server.api_get", side_effect=boom):
        out = _run(ping_insight_api())
    assert out["ok"] is False
    assert out["error"] == "api_unreachable"
    assert "python run.py" in out["hint"]


def test_short_goal_helper():
    from insight_mcp_server import short_goal

    assert short_goal("短") == "短"
    long = "字" * 80
    assert len(short_goal(long)) == 48
    assert short_goal(long).endswith("…")


def test_get_insight_report_requires_session_id():
    from insight_mcp_server import get_insight_report

    out = _run(get_insight_report(session_id="  "))
    assert out["ok"] is False
    assert out["error"] == "session_id_required"


def test_get_insight_progress_requires_session_id():
    from insight_mcp_server import get_insight_progress

    out = _run(get_insight_progress(session_id=""))
    assert out["ok"] is False
    assert out["error"] == "session_id_required"


def test_report_and_progress_with_temp_session(tmp_path, monkeypatch):
    from insight_mcp_server import get_insight_progress, get_insight_report

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    session_store.SESSIONS_DIR.mkdir(parents=True)

    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", runs_root)

    sid = "a" * 32
    run_id = "run_mcp_test_001"
    (runs_root / run_id).mkdir(parents=True)
    report = {
        "schema_version": 2,
        "run_id": run_id,
        "opening": "开场",
        "summary": "一句话结论",
        "creator_advice": ["建议一"],
        "sections": [
            {
                "title": "一、测试",
                "lead": "导语",
                "themes": [
                    {
                        "title": "主题",
                        "body": "正文段落",
                        "evidence_refs": [],
                        "source_refs": [],
                    }
                ],
            }
        ],
        "limitations": [],
        "open_questions": [],
        "warnings": [],
        "layer_states": {},
    }
    (runs_root / run_id / "report_layer.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8"
    )
    session_store.save_session(
        {
            "research_session_id": sid,
            "research_path": "insight",
            "user_goal_raw": "MCP 测试主题",
            "stage": "reported",
            "active_run_id": run_id,
            "report_run_id": run_id,
            "run_ids": [run_id],
            "messages": [],
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        }
    )

    async def body(client):
        with _patch_api_get_to_asgi(client):
            rep = await get_insight_report(session_id=sid)
            prog = await get_insight_progress(session_id=sid)
        assert rep["ok"] is True
        assert rep.get("available") is True
        assert rep.get("summary") == "一句话结论"
        assert rep.get("session_id") == sid
        assert prog["ok"] is True
        assert prog.get("run_id") == run_id
        assert "pipeline" in prog
        assert "artifacts" in prog

    _run(_with_asgi(body))


def test_report_unavailable_when_no_report(tmp_path, monkeypatch):
    from insight_mcp_server import get_insight_report

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    session_store.SESSIONS_DIR.mkdir(parents=True)
    sid = "b" * 32
    session_store.save_session(
        {
            "research_session_id": sid,
            "research_path": "insight",
            "user_goal_raw": "无报告",
            "stage": "created",
            "messages": [],
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        }
    )

    async def body(client):
        with _patch_api_get_to_asgi(client):
            rep = await get_insight_report(session_id=sid)
        assert rep["ok"] is True
        assert rep.get("available") is False
        assert "reason" in rep

    _run(_with_asgi(body))


def test_omit_evidence_items_flag(tmp_path, monkeypatch):
    from insight_mcp_server import get_insight_report

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    session_store.SESSIONS_DIR.mkdir(parents=True)
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", runs_root)

    sid = "c" * 32
    run_id = "run_omit_ev"
    (runs_root / run_id).mkdir(parents=True)
    (runs_root / run_id / "report_layer.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "opening": "",
                "summary": "s",
                "creator_advice": [],
                "sections": [
                    {
                        "title": "T",
                        "lead": "",
                        "themes": [
                            {
                                "title": "th",
                                "body": "body",
                                "evidence_refs": ["e1"],
                                "source_refs": [],
                            }
                        ],
                    }
                ],
                "limitations": [],
                "open_questions": [],
                "warnings": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    session_store.save_session(
        {
            "research_session_id": sid,
            "research_path": "insight",
            "user_goal_raw": "omit",
            "stage": "reported",
            "report_run_id": run_id,
            "run_ids": [run_id],
            "messages": [],
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        }
    )

    async def body(client):
        with _patch_api_get_to_asgi(client):
            # 默认 omit_evidence_items=True
            slim = await get_insight_report(session_id=sid)
        assert slim["ok"] is True
        assert slim.get("omit_evidence_items") is True
        theme = slim["sections"][0]["themes"][0]
        if "evidence_items" in theme:
            assert theme["evidence_items"] == []
            assert theme.get("evidence_items_omitted") is True

    _run(_with_asgi(body))


def test_progress_empty_run_session(tmp_path, monkeypatch):
    from insight_mcp_server import get_insight_progress

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    session_store.SESSIONS_DIR.mkdir(parents=True)
    sid = "d" * 32
    session_store.save_session(
        {
            "research_session_id": sid,
            "research_path": "insight",
            "user_goal_raw": "空进度",
            "stage": "created",
            "messages": [],
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        }
    )

    async def body(client):
        with _patch_api_get_to_asgi(client):
            prog = await get_insight_progress(session_id=sid)
        assert prog["ok"] is True
        assert prog.get("run_id") in ("", None)
        assert "pipeline" in prog
        assert "artifacts" in prog

    _run(_with_asgi(body))
