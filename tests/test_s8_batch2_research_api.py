# -*- coding: utf-8 -*-
"""S8 批次 2：API 层集成测试（真实 HTTP 端点 + 真实 Session 落盘）。

## 为什么要有这一层

上面的 `test_s8_batch2_research_trigger.py` 测的是**服务层**行为契约；
本文件测的是**端到端接线**：

- `POST /research-sessions/{sid}/research-authorization` ⇒ 真的写进 Session
- `POST /research-sessions/{sid}/research-topics`      ⇒ 真的被触发、被后端消费
- `GET  /research-sessions/{sid}/research-topics`      ⇒ 真的能读回 Findings

⚠️ **不发真实 LLM 请求**（综合器被 stub），**不跑真实采集**（`_start_crawl` 被 stub）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    """隔离存储 + stub 掉采集与综合器。"""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services.research import handoff_store, research_topics_service
    from app.services.research import session_store
    from app.services.research.run_store import RUNS_DIR

    sdir = tmp_path / "sessions"
    hdir = tmp_path / "handoffs"
    rdir = tmp_path / "runs"
    ndir = tmp_path / "notes"
    for d in (sdir, hdir, rdir, ndir):
        d.mkdir()
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)

    calls = {"crawl": 0, "synth": 0}

    async def _fake_crawl(session, *, crawl_fn=None, detail_out=None):
        calls["crawl"] += 1
        # ⚠️ S8 批次 4：`_start_crawl` 新增 `detail_out` 输出参数。
        if detail_out is not None:
            detail_out["gate"] = {
                "stage": "retrieval_allowed",
                "passed": True,
                "brief_status": "ready",
            }
            detail_out["keyword_source"] = "research_brief"
            detail_out["keywords"] = ["kw"]
        return "run_api", None

    async def _fake_await(run_id, *, timeout_sec=0.0):
        return "done", {"run_id": run_id, "status": "done"}

    async def _fake_sync(session_id, run_id):
        return []

    def _fake_synth(*a, **k):
        calls["synth"] += 1
        return [], {"llm_called": True, "parse_error": None}, ""

    # ⚠️ 隔离目录里没有真实 Bundle ⇒ 必须 stub 材料加载，
    #    否则研究走到「材料加载后为空」分支（status=empty）。
    def _fake_load(ids):
        from app.models.schemas import CommentAnalysisSnapshot, NoteBundle
        from app.services.research.research_synthesis import (
            bundle_to_work,
            snapshot_to_single,
        )

        works, singles = [], []
        for nid in ids:
            b = NoteBundle(
                note_id=nid,
                title="标题",
                raw_content="正文",
                comments_raw=["评论"],
                comment_snapshot=CommentAnalysisSnapshot(
                    discussion_topic="t",
                    consensus="c",
                    controversy="v",
                    audience_dislikes="d",
                    core_viewpoints=["x"],
                    sentiment_trend="s",
                    golden_quote_sources=[],
                ),
            )
            works.append(bundle_to_work(b))
            singles.append(snapshot_to_single(b))
        return works, singles, []

    monkeypatch.setattr(research_topics_service, "_start_crawl", _fake_crawl)
    monkeypatch.setattr(research_topics_service, "_await_run", _fake_await)
    monkeypatch.setattr(research_topics_service, "_sync_run_materials", _fake_sync)
    monkeypatch.setattr(
        research_topics_service, "_ensure_comment_snapshots", lambda *a, **k: {}
    )
    monkeypatch.setattr(research_topics_service, "_load_materials", _fake_load)
    monkeypatch.setattr(
        "app.services.research.research_synthesis.synthesize_findings", _fake_synth
    )

    client = TestClient(app)
    return {"client": client, "calls": calls, "sessions": sdir}


def _new_session(client, *, mode="reuse") -> str:
    r = client.post("/research-sessions", json={"user_goal_raw": "研究狐狸这个角色"})
    assert r.status_code == 200, r.text
    sid = r.json()["research_session_id"]
    brief = {
        "status": "ready",
        "material_mode": mode,
        "subject": "狐狸这个角色",
        "task_goal": "研究狐狸这个角色的读者争议",
    }
    if mode == "new_crawl":
        # ⚠️ `new_crawl` 要求可执行的 search_keywords（后端 schema 校验）。
        brief["search_keywords"] = ["狐狸"]
    p = client.patch(
        f"/research-sessions/{sid}",
        json={
            "research_brief": brief,
            "material_refs": {"note_ids": ["n_api"]},
        },
    )
    assert p.status_code == 200, p.text
    return sid


# ── 1. 授权端点 ───────────────────────────────────────────────────────


class TestAuthorizationEndpoint:
    def test_grant_writes_to_session(self, api_env):
        client = api_env["client"]
        sid = _new_session(client)

        r = client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "task_api_1", "source": "start_crawl"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["research_authorization"]["granted"] is True
        assert body["research_authorization"]["task_id"] == "task_api_1"
        assert body["research_task_id"] == "task_api_1"

    def test_grant_with_authorized_run(self, api_env):
        client = api_env["client"]
        sid = _new_session(client)

        r = client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "t2", "authorized_run_id": "run_x"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["research_authorization"]["authorized_run_id"] == "run_x"

    def test_research_without_authorization_is_rejected(self, api_env):
        """⚠️ 未授权 ⇒ 不得启动采集。"""
        client = api_env["client"]
        sid = _new_session(client, mode="new_crawl")

        r = client.post(f"/research-sessions/{sid}/research-topics", json={})
        assert r.status_code == 200
        assert r.json()["status"] == "not_authorized"
        assert api_env["calls"]["crawl"] == 0


# ── 1b. 重新授权不得继承旧 run（S8 批次 2 修正）──────────────────────────
#
# 产品决定：
# | 情况                          | 行为                        |
# |-------------------------------|-----------------------------|
# | 同一个任务重试                 | 保留原 task_id 和 run_id     |
# | 同一授权内前端采集交接给后端    | 复用本次授权的 run          |
# | 用户重新授权，模式是 new_crawl | 清空旧 run 关联，创建新采集   |
# | 用户重新授权，模式是 reuse     | 使用已有材料，不采集         |


class TestReauthorizationRunInheritance:
    def test_new_task_does_not_inherit_old_run(self, api_env):
        """⚠️ 核心回归：带着**旧 run + 新 task_id** ⇒ 旧 run 关联必须被丢弃。"""
        client = api_env["client"]
        sid = _new_session(client, mode="new_crawl")

        # 第一次授权：task_A 关联 run_old
        client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "task_A", "authorized_run_id": "run_old"},
        )
        # 第二次授权：**新任务** task_B，但前端仍回传旧 run
        r = client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "task_B", "authorized_run_id": "run_old"},
        )
        assert r.status_code == 200, r.text
        auth = r.json()["research_authorization"]
        assert auth["task_id"] == "task_B"
        assert auth["authorized_run_id"] == "", "新任务不得继承旧 run"
        assert auth["authorized_run_task_id"] == "", "没有 run ⇒ 归属留空"

    def test_same_task_keeps_its_run(self, api_env):
        """⚠️ 同一任务重试 ⇒ 保留原 run（防重复采集）。"""
        client = api_env["client"]
        sid = _new_session(client, mode="new_crawl")

        client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "task_A", "authorized_run_id": "run_ok"},
        )
        r = client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "task_A", "authorized_run_id": "run_ok"},
        )
        assert r.status_code == 200, r.text
        auth = r.json()["research_authorization"]
        assert auth["authorized_run_id"] == "run_ok"
        assert auth["authorized_run_task_id"] == "task_A"

    def test_new_run_for_new_task_is_accepted(self, api_env):
        """⚠️ 「先建 run、后授权」的新流程（带**新** run）必须被放行。"""
        client = api_env["client"]
        sid = _new_session(client, mode="new_crawl")

        # 没有旧授权记录 ⇒ 这是「开始找参考笔记」的正常顺序
        r = client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "task_new", "authorized_run_id": "run_brand_new"},
        )
        assert r.status_code == 200, r.text
        auth = r.json()["research_authorization"]
        assert auth["authorized_run_id"] == "run_brand_new"
        assert auth["authorized_run_task_id"] == "task_new"


# ── 2. 研究触发端点 ───────────────────────────────────────────────────


class TestResearchTriggerEndpoint:
    def test_authorized_research_runs(self, api_env):
        """⚠️ 授权后触发 ⇒ 真的执行（综合器被调用）。"""
        client = api_env["client"]
        sid = _new_session(client)

        client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "t3"},
        )
        r = client.post(
            f"/research-sessions/{sid}/research-topics", json={"task_id": "t3"}
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] in ("done", "empty")
        assert api_env["calls"]["crawl"] == 0

    def test_task_id_is_accepted_and_recorded(self, api_env):
        client = api_env["client"]
        sid = _new_session(client)
        client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "t4"},
        )
        r = client.post(
            f"/research-sessions/{sid}/research-topics", json={"task_id": "t4"}
        )
        assert r.status_code == 200
        assert r.json()["status"] in ("done", "empty")

        # 任务身份应已落到 session 上
        s = client.get(f"/research-sessions/{sid}").json()
        assert s["research_task_id"] == "t4"

    def test_material_mode_is_not_accepted_from_frontend(self, api_env):
        """⚠️ 前端**不得**通过请求体传 material_mode 改变后端判定。"""
        client = api_env["client"]
        sid = _new_session(client, mode="reuse")
        client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "t5"},
        )
        r = client.post(
            f"/research-sessions/{sid}/research-topics",
            json={"task_id": "t5", "material_mode": "new_crawl"},
        )
        assert r.status_code == 200
        # 后端仍按 brief 里的 reuse 判定 ⇒ 不采集
        assert api_env["calls"]["crawl"] == 0

    def test_authorized_run_id_is_recorded(self, api_env):
        """⚠️ 回传的 run 必须进入授权记录。"""
        client = api_env["client"]
        sid = _new_session(client)
        r = client.post(
            f"/research-sessions/{sid}/research-topics",
            json={"task_id": "t6", "authorized_run_id": "run_from_front"},
        )
        assert r.status_code == 200
        s = client.get(f"/research-sessions/{sid}").json()
        auth = s.get("research_authorization") or {}
        assert auth.get("authorized_run_id") == "run_from_front"


# ── 3. 读取端点（Findings 真的能被读回）─────────────────────────────


class TestFindingsReadable:
    def test_findings_are_readable_after_research(self, api_env, monkeypatch):
        """⚠️ M7 闭环：研究完成后 ⇒ GET 能读到结果。"""
        client = api_env["client"]
        sid = _new_session(client)

        # 让综合器返回一条真发现
        # ⚠️ `synthesize_findings` 返回的是 `ResearchFinding`（不是 ValidatedFinding）
        from app.models.schemas import ResearchFinding

        def _fake_synth(*a, **k):
            api_env["calls"]["synth"] += 1
            f = ResearchFinding(
                finding_id="rf_api_01",
                title="狐狸算不算第三者",
                finding="读者确实在争狐狸算不算第三者。",
                why="两边都有原话支撑。",
                note_count=1,
                evidence_count=1,
                comment_evidence_count=1,
                supporting_evidence_count=1,
                supporting_note_count=1,
            )
            return [f], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            _fake_synth,
        )
        # 让材料加载非空
        from app.models.schemas import CommentAnalysisSnapshot, NoteBundle
        from app.services.research.research_synthesis import (
            bundle_to_work,
            snapshot_to_single,
        )

        def _fake_load(ids):
            works, singles = [], []
            for nid in ids:
                b = NoteBundle(
                    note_id=nid,
                    title="标题",
                    raw_content="正文",
                    comments_raw=["评论"],
                    comment_snapshot=CommentAnalysisSnapshot(
                        discussion_topic="t",
                        consensus="c",
                        controversy="v",
                        audience_dislikes="d",
                        core_viewpoints=["x"],
                        sentiment_trend="s",
                        golden_quote_sources=[],
                    ),
                )
                works.append(bundle_to_work(b))
                singles.append(snapshot_to_single(b))
            return works, singles, []

        monkeypatch.setattr(
            "app.services.research.research_topics_service._load_materials", _fake_load
        )

        client.post(
            f"/research-sessions/{sid}/research-authorization",
            json={"task_id": "t7"},
        )
        r = client.post(
            f"/research-sessions/{sid}/research-topics", json={"task_id": "t7"}
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "done"

        # ✅ GET 能读到
        g = client.get(f"/research-sessions/{sid}/research-topics")
        assert g.status_code == 200, g.text
        body = g.json()
        assert body["has_result"] is True
        assert len(body["findings"]) == 1
        assert body["findings"][0]["finding_id"] == "rf_api_01"
