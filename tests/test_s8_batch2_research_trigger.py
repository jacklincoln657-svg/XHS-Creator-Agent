# -*- coding: utf-8 -*-
"""S8 批次 2：研究触发 / 授权 / run 复用 / 请求幂等。

## 覆盖的验收场景（对应批次 2 指令 §三）

| 场景 | 期望 |
|---|---|
| `reuse` | **0** 次新采集，能形成研究结果 |
| `reuse_then_supplement` 初次执行 | **0** 次新采集，先综合已有材料（M9） |
| `new_crawl` | 当前授权对应的采集**恰好 1** 次 |
| 同一任务重复提交 | **0** 次额外采集，不重复生成任务 |
| 同一任务网络重试 | 恢复或复用原任务结果 |
| 用户重新授权相同主题 | 识别为**新**任务，正常执行新研究 |
| 材料尚未同步 | 不得提前使用不完整材料综合 |
| 用户未授权 | **不得**启动采集 |

## 原则

- **不发真实 LLM 请求**（全部 stub）
- **不跑真实采集**（`crawl_fn` / `_start_crawl` 注入 stub）
- 断言的是**行为契约**，不是「让测试通过」
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research import research_authorization as auth_mod  # noqa: E402
from app.services.research import research_topics_service as svc  # noqa: E402


# ── 辅助 ────────────────────────────────────────────────────────────────


class _StubSessionStore:
    """最小 session 存储替身（与 S4 测试一致，但支持授权字段）。"""

    def __init__(self, record: Dict[str, Any]):
        self.record = record
        self.patches: List[Dict[str, Any]] = []

    def load_session(self, session_id: str):
        return self.record

    def patch_session(self, session_id: str, patch: Dict[str, Any]):
        self.patches.append(patch)
        for k, v in patch.items():
            if k in (
                "research_topics",
                "research_topics_input_fingerprint",
                "research_topics_result_version",
                "material_refs",
                "active_run_id",
                "research_authorization",
                "research_task_id",
                "research_topics_task_id",
            ):
                self.record[k] = v
            elif k == "append_run_id":
                runs = list(self.record.get("run_ids") or [])
                if v and v not in runs:
                    runs.append(v)
                self.record["run_ids"] = runs
                self.record["active_run_id"] = v
        return self.record


def _auth(granted=True, task_id="task_1", run_id="", run_owner=None):
    """构造授权记录替身。

    ⚠️ **S8 批次 2 修正**：`run_owner` = 该 run 归属的任务。
    未显式给出时，**默认与 task_id 相同**（模拟「本次授权自己关联的 run」）。
    """
    return {
        "granted": granted,
        "task_id": task_id,
        "authorized_run_id": run_id,
        # ⚠️ 没有归属 ⇒ 复用一律不放行（保守）
        "authorized_run_task_id": (task_id if run_id else "") if run_owner is None else run_owner,
        "material_mode": "",
        "source": "test",
    }


@pytest.fixture
def env(monkeypatch):
    """安装 stub 环境，返回计数句柄。"""
    from app.services.research import session_store as real_session_store

    calls = {"crawl": 0, "synth": 0, "await_run": 0}

    def _install(record: Dict[str, Any]):
        stub = _StubSessionStore(record)
        monkeypatch.setattr(real_session_store, "load_session", stub.load_session)
        monkeypatch.setattr(real_session_store, "patch_session", stub.patch_session)
        return stub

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
        return "run_new", None

    async def _fake_await(run_id, *, timeout_sec=0.0):
        calls["await_run"] += 1
        return "done", {"run_id": run_id, "status": "done"}

    async def _fake_sync(session_id, run_id):
        return []

    def _fake_synth(*a, **k):
        calls["synth"] += 1
        return [], {"llm_called": True, "parse_error": None}, ""

    # ⚠️ 材料必须**非空**才能进入综合（空材料 ⇒ status=empty，不调综合器）。
    #    用真实 `bundle_to_work` 构造（与 S4 测试一致），
    #    避免替身对象缺字段导致下游 `compute_scope_comment_stats` 崩。
    def _fake_load(ids):
        from app.models.schemas import CommentAnalysisSnapshot, NoteBundle
        from app.services.research.research_synthesis import (
            bundle_to_work,
            snapshot_to_single,
        )

        works = []
        singles = []
        for nid in ids:
            bundle = NoteBundle(
                note_id=nid,
                title="标题",
                raw_content="正文内容",
                comments_raw=["评论一"],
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
            works.append(bundle_to_work(bundle))
            singles.append(snapshot_to_single(bundle))
        return works, singles, []

    monkeypatch.setattr(svc, "_start_crawl", _fake_crawl)
    monkeypatch.setattr(svc, "_await_run", _fake_await)
    monkeypatch.setattr(svc, "_sync_run_materials", _fake_sync)
    monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
    monkeypatch.setattr(svc, "_load_materials", _fake_load)
    monkeypatch.setattr(
        "app.services.research.research_synthesis.synthesize_findings", _fake_synth
    )

    return {"install": _install, "calls": calls, "monkeypatch": monkeypatch}


def _session(mode="reuse", note_ids=None, **extra):
    """构造 session 替身。

    ⚠️ **S8 批次 2 修正**：`research_authorization.task_id` 与
    `research_task_id` 必须**一致**（真实后端由授权端点同时写入），
    否则 run 归属校验会认为二者不是同一个任务。
    """
    sess = {
        "research_session_id": "s1",
        "research_brief": {"status": "ready", "material_mode": mode},
        "material_refs": {"note_ids": list(note_ids or [])},
        "research_authorization": _auth(),
        # ⚠️ **S8 批次 4.5 · M2-g**：这些用例测的是**第二轮**（定向研究）
        #    ⇒ 必须有已确认方向，否则会被守卫判成「第一轮 ⇒ 不综合」。
        "intent_pack": {"confirmed_title": "角色动机分析"},
    }
    sess.update(extra)
    # ⚠️ 让授权记录的 task_id 与 session 的任务身份保持一致
    #    （除非调用方**显式**给了不同的授权 task_id —— 那正是
    #     「重新授权」场景，需要保留不一致以便测试归属校验）
    task_id = str(sess.get("research_task_id") or "").strip()
    auth = dict(sess.get("research_authorization") or {})
    explicit_auth_task = str(auth.get("task_id") or "").strip()
    if task_id and explicit_auth_task in ("", "task_1"):
        auth["task_id"] = task_id
    run_id = str(auth.get("authorized_run_id") or "").strip()
    if run_id and not auth.get("authorized_run_task_id"):
        auth["authorized_run_task_id"] = auth.get("task_id") or task_id
    sess["research_authorization"] = auth
    return sess


# ── 1. 用户授权 ────────────────────────────────────────────────────────


class TestUserAuthorization:
    def test_not_authorized_does_not_crawl_or_synthesize(self, env):
        """⚠️ **未授权 ⇒ 不得启动采集**（Q4）。"""
        sess = _session("new_crawl", note_ids=["n1"])
        sess["research_authorization"] = _auth(granted=False)
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert out["status"] == "not_authorized"
        assert env["calls"]["crawl"] == 0
        assert env["calls"]["synth"] == 0

    def test_brief_ready_alone_is_not_authorization(self, env):
        """⚠️ `research_brief.status == "ready"` **不等于**授权。"""
        sess = _session("new_crawl", note_ids=["n1"])
        sess.pop("research_authorization")
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert out["status"] == "not_authorized"
        assert env["calls"]["crawl"] == 0

    def test_authorization_is_required_for_reuse_too(self, env):
        """⚠️ `reuse` 也需要授权 —— 用户没点开始就不该研究。"""
        sess = _session("reuse", note_ids=["n1"])
        sess["research_authorization"] = _auth(granted=False)
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert out["status"] == "not_authorized"
        assert env["calls"]["synth"] == 0

    def test_authorized_proceeds(self, env):
        sess = _session("reuse", note_ids=["n1"])
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert out["status"] in ("done", "empty")
        assert env["calls"]["crawl"] == 0


# ── 2. 三种 material_mode 的语义 ──────────────────────────────────────


class TestMaterialModeSemantics:
    def test_reuse_does_not_crawl(self, env):
        """`reuse` ⇒ **0** 次采集，能形成研究结果。"""
        sess = _session("reuse", note_ids=["n1"])
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0
        assert env["calls"]["synth"] == 1
        assert out["status"] == "done"

    def test_reuse_then_supplement_first_run_does_not_crawl(self, env):
        """⚠️ **M9**：`reuse_then_supplement` 初次执行 **0** 次采集。"""
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0, "初次执行不得擅自采集"
        assert env["calls"]["synth"] == 1, "应先用已有材料综合"
        assert out["status"] == "done"

    def test_reuse_then_supplement_never_crawls_even_without_run(self, env):
        """⚠️ M9：即使没有任何 run，`reuse_then_supplement` 也不采集。"""
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        sess["research_authorization"] = _auth(run_id="")
        env["install"](sess)

        asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0

    def test_new_crawl_crawls_exactly_once(self, env):
        """`new_crawl` ⇒ 采集**恰好 1** 次。"""
        sess = _session("new_crawl", note_ids=[])
        sess["research_brief"]["search_keywords"] = ["关键词"]
        env["install"](sess)

        asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 1

    def test_new_crawl_with_existing_active_run_does_not_recrawl(self, env):
        """已有 `active_run_id` ⇒ 接上同一 run，**不**重新采集。"""
        sess = _session("new_crawl", note_ids=[], active_run_id="run_x")
        sess["research_brief"]["search_keywords"] = ["关键词"]
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0
        assert out["run_id"] == "run_x"

    def test_three_modes_are_not_merged(self, env):
        """⚠️ 三种模式**不得**走同一条采集路径。"""
        crawl_counts = {}
        for mode in ("reuse", "reuse_then_supplement", "new_crawl"):
            calls = {"crawl": 0}

            async def _crawl(session, *, crawl_fn=None, detail_out=None, _c=calls):
                _c["crawl"] += 1
                # ⚠️ S8 批次 4：`_start_crawl` 新增 `detail_out` 输出参数。
                if detail_out is not None:
                    detail_out["gate"] = {
                        "stage": "retrieval_allowed",
                        "passed": True,
                        "brief_status": "ready",
                    }
                    detail_out["keyword_source"] = "research_brief"
                    detail_out["keywords"] = ["k"]
                return "run_new", None

            env["monkeypatch"].setattr(svc, "_start_crawl", _crawl)
            sess = _session(mode, note_ids=["n1"])
            if mode == "new_crawl":
                sess["research_brief"]["search_keywords"] = ["k"]
            env["install"](sess)
            asyncio.run(svc.run_research("s1"))
            crawl_counts[mode] = calls["crawl"]

        assert crawl_counts == {
            "reuse": 0,
            "reuse_then_supplement": 0,
            "new_crawl": 1,
        }


# ── 3. run 复用（M1/M2）────────────────────────────────────────────────


class TestRunReuse:
    def test_authorized_completed_run_is_reused(self, env, monkeypatch):
        """⚠️ 前端已完成本次授权的采集 ⇒ 后端**复用**，**不**再采集（M1）。"""
        from app.services.research import handoff_store

        monkeypatch.setattr(
            handoff_store,
            "build_refs_from_run_result",
            lambda rid: ({"note_ids": ["n1"], "run_ids": [rid], "run_id": rid}, [], None),
        )
        monkeypatch.setattr(
            "app.services.research.run_store.load_run",
            lambda rid: {"run_id": rid, "status": "done"},
        )

        sess = _session(
            "new_crawl",
            note_ids=["n1"],
            research_authorization=_auth(run_id="run_ok"),
        )
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0, "本次授权的采集已完成，不得重复"
        assert out["run_id"] == "run_ok"

    def test_unrelated_run_is_not_reused(self, env, monkeypatch):
        """⚠️ `material_refs` / `run_ids` 里有历史 run，**但不属于本次授权**
        ⇒ 不得当作可复用（否则会拿历史材料冒充本次授权的结果）。"""
        from app.services.research import handoff_store

        monkeypatch.setattr(
            handoff_store,
            "build_refs_from_run_result",
            lambda rid: ({"note_ids": ["n1"], "run_ids": [rid], "run_id": rid}, [], None),
        )
        monkeypatch.setattr(
            "app.services.research.run_store.load_run",
            lambda rid: {"run_id": rid, "status": "done"},
        )

        # ⚠️ 本次授权**没有**关联任何 run；只有历史 run_ids 和材料
        sess = _session(
            "new_crawl",
            note_ids=["n1"],
            research_authorization=_auth(run_id=""),
            run_ids=["run_old"],
        )
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 1, "历史 run 不得冒充本次授权的采集"
        assert out["run_id"] == "run_new"

    def test_run_with_unsynced_materials_is_not_reused(self, env, monkeypatch):
        """⚠️ 材料**尚未同步** ⇒ 不得提前使用（否则会用不完整材料综合）。

        ⚠️ 但**不得**因此重新采集 ——
        本次授权的采集已经发生过，重复采集是更严重的错误（M1）。
        ⇒ 正确行为：**接上同一个 run**（不重采），但**不**把未同步的材料算进研究。
        """
        from app.services.research import handoff_store

        monkeypatch.setattr(
            handoff_store,
            "build_refs_from_run_result",
            lambda rid: ({"note_ids": ["n_not_synced"], "run_ids": [rid], "run_id": rid}, [], None),
        )
        monkeypatch.setattr(
            "app.services.research.run_store.load_run",
            lambda rid: {"run_id": rid, "status": "done"},
        )

        sess = _session(
            "new_crawl",
            note_ids=["n1"],  # n_not_synced 不在里面 ⇒ 未同步
            research_authorization=_auth(run_id="run_unsynced"),
        )
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0, "本次授权的采集已发生 ⇒ 不得重复采集"
        assert out["run_id"] == "run_unsynced", "应接上同一个 run"
        # ⚠️ 未同步的材料（n_not_synced）**不得**进入研究
        assert out["research_topics"] is not None
        used = (out["research_topics"].get("scope") or {}).get("note_ids_used") or []
        assert "n_not_synced" not in used

    def test_failed_run_is_not_reusable(self, env):
        """失败/中断的 run ⇒ 不可复用。"""
        sess = {
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "new_crawl",
                               "search_keywords": ["k"]},
            "material_refs": {"note_ids": ["n1"]},
            "research_authorization": _auth(run_id="run_failed"),
        }
        assert not auth_mod.run_is_reusable(
            sess, run_id="run_failed", run_status="failed"
        )

    def test_authorized_run_in_progress_is_not_recrawled(self, env, monkeypatch):
        """⚠️ **M1 关键**：本次授权已关联 run（哪怕还在跑）⇒ **绝不**再采集。

        这是「前端已启动采集 → 后端又采一次」的重复采集防线。
        """
        from app.services.research import handoff_store

        monkeypatch.setattr(
            handoff_store,
            "build_refs_from_run_result",
            lambda rid: ({"note_ids": ["n1"], "run_ids": [rid], "run_id": rid}, [], None),
        )
        monkeypatch.setattr(
            "app.services.research.run_store.load_run",
            lambda rid: {"run_id": rid, "status": "running"},
        )

        sess = _session(
            "new_crawl",
            note_ids=["n1"],
            research_authorization=_auth(run_id="run_inflight"),
        )
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0, "本次授权的采集已在进行 ⇒ 不得重复采集"
        assert out["run_id"] == "run_inflight"

    def test_crawl_result_is_bound_to_authorization(self, env):
        """⚠️ 后端自己开采集时 ⇒ 必须把 run 记到授权上（否则重试会再采）。"""
        sess = _session("new_crawl", note_ids=[])
        sess["research_brief"]["search_keywords"] = ["k"]
        env["install"](sess)

        asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 1
        auth = sess.get("research_authorization") or {}
        assert auth.get("authorized_run_id") == "run_new", "采集结果必须绑定到授权"


# ── 4. 任务身份与请求幂等（M3）────────────────────────────────────────


class TestTaskIdentityAndIdempotency:
    def test_same_task_retry_is_idempotent(self, env):
        """⚠️ 同一任务重试 ⇒ **0** 次额外采集，不重复生成任务。"""
        sess = _session("reuse", note_ids=["n1"], research_task_id="task_A")
        sess["research_topics"] = {"summary": "原结果", "findings": []}
        sess["research_topics_input_fingerprint"] = svc._input_fingerprint(
            sess, ["n1"]
        )
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", task_id="task_A"))

        assert env["calls"]["crawl"] == 0
        assert env["calls"]["synth"] == 0
        assert out["status"] == "done"
        assert out["research_topics"]["summary"] == "原结果"
        assert out["agent_trace"]["path"] == "idempotent_same_task"

    def test_new_task_with_same_input_executes_normally(self, env):
        """⚠️ 用户**重新授权**相同主题 ⇒ 识别为**新**任务，正常执行。"""
        sess = _session("reuse", note_ids=["n1"], research_task_id="task_A")
        # 旧结果存在且指纹相同 —— 若误用指纹判幂等，这里会错误地返回旧结果
        sess["research_topics"] = {"summary": "旧结果", "findings": []}
        sess["research_topics_input_fingerprint"] = svc._input_fingerprint(
            sess, ["n1"]
        )
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", task_id="task_B"))

        assert out["agent_trace"]["path"] != "idempotent_same_task"
        assert env["calls"]["synth"] == 1, "新任务必须真正执行研究"
        assert out["research_topics"]["summary"] != "旧结果"

    def test_task_id_is_not_input_fingerprint(self, env):
        """⚠️ 任务身份 ≠ 输入指纹（职责分离）。"""
        sess = _session("reuse", note_ids=["n1"], research_task_id="task_A")
        env["install"](sess)

        asyncio.run(svc.run_research("s1", task_id="task_B"))

        # 换任务身份 ⇒ session 上的任务身份应更新为新任务
        assert sess["research_task_id"] == "task_B"

    def test_reauthorization_after_authorization_endpoint_is_new_task(self, env):
        """⚠️ **实测缺陷回归**：授权端点已写入新 task_id 后再触发研究。

        真实链路：用户点「重新研究」
          ① POST /research-authorization  ⇒ session.research_task_id = task_B
          ② POST /research-topics (task_id=task_B)

        ⚠️ 若幂等判据用「session 当前授权任务」比，
           ① 之后 session 上已是 task_B ⇒ ② 会把**旧任务**的 Findings
           当成 task_B 的幂等返回 ⇒ 用户重新授权后看到的仍是旧结果。
        ⇒ 幂等键必须是「**产出该结果的任务**」= `research_topics_task_id`。
        """
        # 旧任务 task_A 产出了结果
        sess = _session("reuse", note_ids=["n1"], research_task_id="task_A")
        sess["research_topics"] = {"summary": "旧结果", "findings": []}
        sess["research_topics_input_fingerprint"] = svc._input_fingerprint(
            sess, ["n1"]
        )
        sess["research_topics_task_id"] = "task_A"
        env["install"](sess)

        # ① 用户重新授权 ⇒ session 上的任务身份变成 task_B
        sess["research_task_id"] = "task_B"
        sess["research_authorization"] = _auth(task_id="task_B")

        # ② 用新任务身份触发研究
        out = asyncio.run(svc.run_research("s1", task_id="task_B"))

        assert out["agent_trace"]["path"] != "idempotent_same_task", (
            "重新授权后不得把旧任务的结果当作新任务的幂等返回"
        )
        assert env["calls"]["synth"] == 1, "新任务必须真正执行研究"
        assert out["research_topics"]["summary"] != "旧结果"
        # 结果归属新任务
        assert sess["research_topics_task_id"] == "task_B"

    def test_same_task_after_authorization_endpoint_still_idempotent(self, env):
        """⚠️ 授权端点写入的**同一** task_id ⇒ 仍然是同一任务（幂等）。"""
        sess = _session("reuse", note_ids=["n1"], research_task_id="task_A")
        sess["research_topics"] = {"summary": "旧结果", "findings": []}
        sess["research_topics_input_fingerprint"] = svc._input_fingerprint(
            sess, ["n1"]
        )
        sess["research_topics_task_id"] = "task_A"
        env["install"](sess)

        # 授权端点用**同一个** task_id 重新写入授权
        sess["research_authorization"] = _auth(task_id="task_A")

        out = asyncio.run(svc.run_research("s1", task_id="task_A"))

        assert out["agent_trace"]["path"] == "idempotent_same_task"
        assert env["calls"]["synth"] == 0, "同一任务重试不得重复综合"
        assert out["research_topics"]["summary"] == "旧结果"

    def test_same_task_does_not_create_second_crawl(self, env):
        """⚠️ 同一任务重试 ⇒ 不得产生第二次采集。"""
        sess = _session("new_crawl", note_ids=[], research_task_id="task_A")
        sess["research_brief"]["search_keywords"] = ["k"]
        env["install"](sess)

        asyncio.run(svc.run_research("s1", task_id="task_A"))
        first = env["calls"]["crawl"]

        # 第二次：同一任务 ⇒ 应被幂等拦下
        asyncio.run(svc.run_research("s1", task_id="task_A"))
        assert env["calls"]["crawl"] == first

    def test_authorization_task_id_binds_to_request(self, env):
        """⚠️ 授权记录里的 task_id 与请求的 task_id 一致时才算同一任务。"""
        sess = _session("reuse", note_ids=["n1"], research_task_id="task_A")
        env["install"](sess)
        assert auth_mod.same_task(sess, "task_A")
        assert not auth_mod.same_task(sess, "task_B")
        assert not auth_mod.same_task(sess, "")


# ── 5. 授权与 run 的关联机制 ───────────────────────────────────────────


class TestAuthorizationRunBinding:
    def test_authorized_run_id_is_readable(self):
        sess = {"research_authorization": _auth(run_id="run_42")}
        assert auth_mod.authorized_run_id(sess) == "run_42"

    def test_no_authorization_means_no_run(self):
        assert auth_mod.authorized_run_id({}) == ""
        assert not auth_mod.has_authorization({})

    def test_build_authorization_shape(self):
        a = auth_mod.build_authorization(
            granted=True, task_id="t", run_id="r", source="s"
        )
        assert a["granted"] is True
        assert a["task_id"] == "t"
        assert a[auth_mod.AUTH_RUN_FIELD] == "r"

    def test_task_ids_are_unique(self):
        ids = {auth_mod.new_task_id() for _ in range(50)}
        assert len(ids) == 50


# ── 6. 重新授权不得继承旧 run（S8 批次 2 修正）────────────────────────────
#
# 产品决定：
# | 情况                          | 行为                        |
# |-------------------------------|-----------------------------|
# | 同一个任务重试                 | 保留原 task_id 和 run_id     |
# | 同一授权内前端采集交接给后端    | 复用本次授权的 run          |
# | 用户重新授权，模式是 new_crawl | 清空旧 run 关联，创建新采集   |
# | 用户重新授权，模式是 reuse     | 使用已有材料，不采集         |


class TestReauthorizationDoesNotInheritRun:
    def test_new_task_cannot_inherit_old_run(self):
        """⚠️ 新任务 ⇒ 旧 run 的归属校验必须失败。"""
        sess = _session(
            "new_crawl",
            note_ids=["n1"],
            research_task_id="task_B",
            research_authorization=_auth(task_id="task_A", run_id="run_old"),
        )
        # 授权记录的 task_id 是 task_A，run 归属也是 task_A
        assert auth_mod.run_belongs_to_task(sess, "task_A") is True
        # 但本次执行的任务是 task_B ⇒ 不得复用旧 run
        assert auth_mod.run_belongs_to_task(sess, "task_B") is False

    def test_same_task_keeps_its_run(self):
        """⚠️ 同一任务 ⇒ run 归属校验必须通过（防误伤合法接力）。"""
        sess = _session(
            "new_crawl",
            note_ids=["n1"],
            research_task_id="task_A",
            research_authorization=_auth(task_id="task_A", run_id="run_ok"),
        )
        assert auth_mod.run_belongs_to_task(sess, "task_A") is True

    def test_run_without_owner_is_never_reused(self):
        """⚠️ 旧 session 的授权记录没有归属字段 ⇒ 保守不放行复用。"""
        sess = {
            "research_authorization": {
                "granted": True,
                "task_id": "task_A",
                "authorized_run_id": "run_legacy",
            },
            "material_refs": {"note_ids": ["n1"]},
        }
        assert auth_mod.run_belongs_to_task(sess, "task_A") is False

    def test_reauthorization_with_new_crawl_triggers_new_crawl(self, env):
        """⚠️ **核心回归**：重新授权 + `new_crawl` ⇒ 必须真的新采集一次。

        旧行为：新任务沿用旧 `authorized_run_id` ⇒ 复用旧 run ⇒ 0 次采集。
        """
        sess = _session(
            "new_crawl",
            note_ids=["n1"],
            research_task_id="task_B",
            research_authorization=_auth(task_id="task_A", run_id="run_old"),
        )
        sess["research_brief"]["search_keywords"] = ["k"]
        env["install"](sess)

        asyncio.run(svc.run_research("s1", task_id="task_B"))

        assert env["calls"]["crawl"] == 1, (
            "重新授权的新任务不得复用旧任务的 run ⇒ 本次授权要求的新采集必须发生"
        )

    def test_reauthorization_with_reuse_does_not_crawl(self, env):
        """⚠️ 重新授权 + `reuse` ⇒ 用已有材料，不采集。"""
        sess = _session(
            "reuse",
            note_ids=["n1"],
            research_task_id="task_B",
            research_authorization=_auth(task_id="task_A", run_id="run_old"),
        )
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", task_id="task_B"))

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "done"

    def test_same_task_retry_still_reuses_run(self, env):
        """⚠️ 同一任务重试 ⇒ 仍然复用本次授权的 run（不得重复采集）。"""
        sess = _session(
            "new_crawl",
            note_ids=["n1"],
            research_task_id="task_A",
            research_authorization=_auth(task_id="task_A", run_id="run_ok"),
        )
        env["install"](sess)

        asyncio.run(svc.run_research("s1", task_id="task_A"))

        # 该 run 状态由 stub 决定；若可复用则不新增采集
        assert env["calls"]["crawl"] == 0, "同一任务的 run 必须复用"

    def test_build_authorization_records_run_owner(self):
        """⚠️ 授权记录必须记住「run 属于哪个任务」。"""
        a = auth_mod.build_authorization(
            granted=True, task_id="task_A", run_id="run_1", source="s"
        )
        assert a[auth_mod.AUTH_RUN_OWNER_FIELD] == "task_A"
        # 没有 run 时归属留空 ⇒ 一律不放行复用
        b = auth_mod.build_authorization(granted=True, task_id="task_A", source="s")
        assert b[auth_mod.AUTH_RUN_OWNER_FIELD] == ""

    def test_current_task_id_prefers_authorization_record(self):
        """⚠️ 授权记录是任务身份的权威来源。"""
        sess = {
            "research_task_id": "task_session",
            "research_authorization": _auth(task_id="task_auth"),
        }
        assert auth_mod.current_task_id(sess) == "task_auth"
        # 没有授权记录时退回 session 字段
        assert auth_mod.current_task_id({"research_task_id": "task_session"}) == "task_session"
