"""洞察会话列表的历史状态区分（旧报告标注 + 新报告归属）。

## 覆盖（对应旧报告机制退出的阶段 4）

1. `has_report` **只**认新报告归属 `report_run_id`，不看历史 `exploration_report`
2. `legacy_report` 只在「有旧 `exploration_report` 且无新 `report_run_id`」时为真
3. 两者互斥：有报告归属时不得标成旧报告
4. 非洞察路径的会话不进入洞察列表（不被误标）
5. 历史 JSON 原样保留，不被迁移或改写
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from app.services.research import session_store as ss

SID = "b" * 32
SID2 = "c" * 32


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "SESSIONS_DIR", tmp_path)
    return tmp_path


def _write(store_dir: Path, sid: str, record: Dict[str, Any]) -> None:
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / f"{sid}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8"
    )


def _base(sid: str, **over: Any) -> Dict[str, Any]:
    rec: Dict[str, Any] = {
        "research_session_id": sid,
        "research_path": "insight",
        "stage": "completed",
    }
    rec.update(over)
    return rec


def _row(sid: str) -> Dict[str, Any]:
    rows = ss.list_insight_session_summaries()
    for r in rows:
        if r["research_session_id"] == sid:
            return r
    raise AssertionError(f"session {sid} not listed")


def test_new_report_marks_has_report_not_legacy(store):
    _write(store, SID, _base(SID, report_run_id="run_new_1"))
    row = _row(SID)
    assert row["has_report"] is True
    assert row["legacy_report"] is False


def test_legacy_report_only_marks_legacy(store):
    """只有旧 exploration_report ⇒ 旧报告；has_report 必须为 False。"""
    _write(store, SID, _base(SID, exploration_report={"summary": "旧报告"}))
    row = _row(SID)
    assert row["has_report"] is False
    assert row["legacy_report"] is True


def test_both_present_prefers_new_report(store):
    """同时存在时以新报告为准，不得再标成旧报告。"""
    _write(
        store,
        SID,
        _base(SID, report_run_id="run_new_2", exploration_report={"summary": "旧"}),
    )
    row = _row(SID)
    assert row["has_report"] is True
    assert row["legacy_report"] is False


def test_no_report_at_all(store):
    _write(store, SID, _base(SID))
    row = _row(SID)
    assert row["has_report"] is False
    assert row["legacy_report"] is False


def test_empty_legacy_container_is_not_legacy(store):
    """空字典/None 的旧容器不算「有旧报告」。"""
    _write(store, SID, _base(SID, exploration_report={}))
    _write(store, SID2, _base(SID2, exploration_report=None))
    assert _row(SID)["legacy_report"] is False
    assert _row(SID2)["legacy_report"] is False


def test_creation_session_not_in_insight_list(store):
    """创作路径会话不得出现在洞察列表，也就不会被误标旧报告。"""
    _write(
        store,
        SID,
        {
            "research_session_id": SID,
            "research_path": "creation",
            "exploration_report": {"summary": "x"},
        },
    )
    rows = ss.list_insight_session_summaries()
    assert all(r["research_session_id"] != SID for r in rows)


def test_legacy_json_is_not_migrated(store):
    """读取列表不得改写历史 JSON。"""
    rec = _base(SID, exploration_report={"summary": "旧报告"})
    _write(store, SID, rec)
    before = (store / f"{SID}.json").read_text(encoding="utf-8")
    ss.list_insight_session_summaries()
    after = (store / f"{SID}.json").read_text(encoding="utf-8")
    assert before == after
