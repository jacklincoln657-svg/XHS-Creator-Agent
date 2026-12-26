"""S6 收尾：PATCH 用户选择的**状态码契约**。

## 契约（GPT-6 审查恢复 S6 v5 原定约定）

| 错误情况 | HTTP |
|---|---|
| `result_version_conflict`（版本不匹配 / 指纹重算不一致 / freshness 非 fresh） | **409** |
| `unknown_finding_id`（finding_id 不属于当前结果） | **422** |

## 硬约束

- **整单拒绝**：任一 `finding_id` 无效 → 整个提交被拒，**一个都不保存**
- 校验与写入原子（`update_session_if` 锁内）→ 失败时 Session **一个字节都不变**
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.services.research import session_store


@pytest.fixture()
def session_root(tmp_path, monkeypatch):
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(
        "app.services.research.handoff_store.HANDOFFS_DIR", hdir
    )
    return {"sessions": sdir, "handoffs": hdir}


def _topics() -> Dict[str, Any]:
    return {
        "summary": "测试发现",
        "findings": [
            {
                "finding_id": "rf_01",
                "title": "发现一",
                "finding": "内容",
                "why": "原因",
                "supporting_evidence": [],
                "counter_evidence": [],
                "note_count": 1,
                "comment_evidence_count": 0,
                "evidence_count": 0,
                "confidence_phrase": "证据有限",
                "limitations": "样本少",
                "next_actions": [],
            }
        ],
        "scope": {},
        "limitations": [],
        "degraded": [],
        "note_ids_used": ["n1"],
    }


def _seed(session_root, *, version="ver_A", fingerprint="__real__", extra=None) -> str:
    """建一个带研究结果 + 指纹 + 版本 的 Session。

    ⚠️ 默认用**真实**指纹（按当前 Session 状态重算）——
    否则重算指纹与存储指纹必然不一致 → 永远 409，测不到真实路径。
    """
    rec = session_store.create_session(user_goal_raw="找选题")
    sid = rec["research_session_id"]
    patch: Dict[str, Any] = {
        "research_brief": {
            "status": "ready",
            "subject": "职场试用期",
            "task_goal": "搜集真实吐槽",
            "content_angle": "新人视角",
            "search_keywords": ["试用期"],
            "confidence": "medium",
        },
        "research_topics": _topics(),
    }
    if version is not None:
        patch["research_topics_result_version"] = version
    session_store.patch_session(sid, patch)

    if fingerprint == "__real__":
        from app.services.research.research_topics_service import (
            compute_current_input_fingerprint,
        )

        fingerprint = compute_current_input_fingerprint(
            session_store.load_session(sid)
        )
    if fingerprint is not None:
        session_store.patch_session(
            sid, {"research_topics_input_fingerprint": fingerprint}
        )
    if extra:
        session_store.patch_session(sid, extra)
    return sid


def _client() -> TestClient:
    from app.main import app

    return TestClient(app)


def _post_selection(client: TestClient, sid: str, **kw) -> Any:
    body: Dict[str, Any] = {
        "result_version": kw.get("result_version", "ver_A"),
        "selections": kw.get(
            "selections",
            [{"finding_id": "rf_01", "status": "accepted"}],
        ),
    }
    return client.patch(
        f"/research-sessions/{sid}",
        json={"research_findings_selection": body},
    )


# ── 1. 版本冲突 → 409 ──────────────────────────────────────────────────


class TestSelectionStatusCodes:
    def test_version_mismatch_returns_409(self, session_root):
        sid = _seed(session_root)
        r = _post_selection(_client(), sid, result_version="ver_OLD")
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == "result_version_conflict"

    def test_missing_stored_version_returns_409(self, session_root):
        """结果没有版本 → 无法确认是哪一版 → 409。"""
        sid = _seed(session_root, version=None)
        r = _post_selection(_client(), sid)
        assert r.status_code == 409, r.text

    def test_unknown_finding_id_returns_422(self, session_root):
        sid = _seed(session_root)
        r = _post_selection(
            _client(),
            sid,
            selections=[{"finding_id": "rf_99", "status": "accepted"}],
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == "unknown_finding_id"

    def test_partial_valid_findings_rejected_entirely_422(self, session_root):
        """2 有效 + 1 无效 → 整单拒绝（422），一个都不保存。"""
        sid = _seed(session_root)
        client = _client()
        r = _post_selection(
            client,
            sid,
            selections=[
                {"finding_id": "rf_01", "status": "accepted"},
                {"finding_id": "rf_99", "status": "accepted"},
            ],
        )
        assert r.status_code == 422, r.text
        rec = session_store.load_session(sid)
        assert rec.get("research_findings_selection") is None

    def test_fingerprint_mismatch_returns_409(self, session_root):
        """版本对、但指纹变了 → 409（版本单独不够）。"""
        sid = _seed(session_root)
        # 直接改材料集合 → 重算指纹与存储指纹不一致
        rec = session_store.load_session(sid)
        rec["material_refs"] = {"note_ids": ["n1", "n2", "n3"]}
        session_store.patch_session(sid, {"material_refs": rec["material_refs"]})
        r = _post_selection(_client(), sid)
        assert r.status_code == 409, r.text

    def test_missing_fingerprint_returns_409(self, session_root):
        """没有指纹 → freshness=unknown → 409（不假装 fresh）。"""
        sid = _seed(session_root, fingerprint=None)
        r = _post_selection(_client(), sid)
        assert r.status_code == 409, r.text

    def test_rejected_submission_writes_nothing(self, session_root):
        """409 之后 Session 里没有任何选择残留。"""
        sid = _seed(session_root)
        client = _client()
        r = _post_selection(client, sid, result_version="ver_OLD")
        assert r.status_code == 409
        rec = session_store.load_session(sid)
        assert rec.get("research_findings_selection") is None

    def test_valid_submission_succeeds(self, session_root):
        """正常路径：200。"""
        sid = _seed(session_root)
        r = _post_selection(_client(), sid)
        assert r.status_code == 200, r.text
        rec = session_store.load_session(sid)
        sel = rec.get("research_findings_selection")
        assert sel and sel["selections"][0]["finding_id"] == "rf_01"
        assert sel["result_version"] == "ver_A"


# ── 2. 指纹只算一次（不重复调用同一条计算链）──────────────────────────


class TestFingerprintComputedOnce:
    def test_compute_called_exactly_once_per_submit(self, session_root, monkeypatch):
        """提交时当前输入指纹**只算一次** —— freshness 复用同一次结果。

        ⚠️ 计数从**提交那一刻**开始（seed 阶段也要算一次真实指纹，故先排除）。
        """
        import app.services.research.research_topics_service as rts

        calls: List[str] = []
        real = rts.compute_current_input_fingerprint

        def counting(session):
            calls.append("call")
            return real(session)

        monkeypatch.setattr(
            rts, "compute_current_input_fingerprint", counting
        )

        sid = _seed(session_root)  # seed 期间会算一次（真实指纹）
        calls.clear()  # ← 只统计**提交**期间的调用

        r = _post_selection(_client(), sid)
        assert r.status_code == 200, r.text
        assert len(calls) == 1, f"指纹应只算一次，实际 {len(calls)} 次"
