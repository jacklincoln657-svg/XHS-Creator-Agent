"""
Stage 6 A6-9 / S1：session_store.patch_session 白名单对 research_topics 的支持。

测试数据落在临时目录，不污染 data/research_sessions。
"""
import json

import pytest

from app.models.schemas import ResearchScope, ResearchTopicsResult
from app.services.research import session_store


@pytest.fixture()
def tmp_session(tmp_path, monkeypatch):
    """把 session 目录指向临时目录，避免污染 data/raw/research_sessions。"""
    root = tmp_path / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(session_store, "SESSIONS_DIR", root)
    # session id 必须匹配 ^[a-fA-F0-9]{16,64}$
    sid = "a1b2c3d4e5f60718"
    record = {
        "research_session_id": sid,
        "stage": "created",
        "created_at": "2026-11-25T00:00:00",
        "updated_at": "2026-11-25T00:00:00",
    }
    (root / f"{sid}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8"
    )
    return sid


def test_patch_session_persists_research_topics(tmp_session):
    """research_topics 必须在白名单内并真正落盘。"""
    result = ResearchTopicsResult(
        summary="调查完成",
        scope=ResearchScope(notes_used=3, sampling="engagement_order"),
        limitations=["采样按互动量排序，可能偏向热门笔记"],
        note_ids_used=["n1", "n2"],
        created_at="2026-11-25T00:00:00",
    )
    out = session_store.patch_session(
        tmp_session, {"research_topics": result.model_dump()}
    )
    assert out.get("research_topics") is not None
    assert out["research_topics"]["summary"] == "调查完成"
    assert out["research_topics"]["scope"]["notes_used"] == 3

    reloaded = session_store.load_session(tmp_session)
    assert reloaded is not None
    assert reloaded["research_topics"]["note_ids_used"] == ["n1", "n2"]


def test_patch_session_can_clear_research_topics(tmp_session):
    """显式 None 允许清空（用户重跑研究时覆盖旧结果）。"""
    session_store.patch_session(
        tmp_session,
        {"research_topics": ResearchTopicsResult(summary="第一轮").model_dump()},
    )
    out = session_store.patch_session(tmp_session, {"research_topics": None})
    assert out.get("research_topics") is None


def test_patch_session_ignores_unknown_key(tmp_session):
    """未在白名单内的键不应被写入（逐字段白名单语义保持）。"""
    out = session_store.patch_session(tmp_session, {"totally_unknown_key": "x"})
    assert "totally_unknown_key" not in out
