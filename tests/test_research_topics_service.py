"""S4 定向测试：选题研究编排层。

## 原则

- **不发真实 LLM 请求**（全部 stub / 注入）
- **不跑真实采集**（`crawl_fn` 注入 stub）
- 断言的是「路径判定 / 材料口径 / 幂等 / 预算边界」，
  **不是**「让测试通过」
- 绝不为通过测试而修改业务判定

## 覆盖

1. C2 统计语义修正（success + 0 不被误报为真实零）
2. 双路径调度（后端唯一分流点）
3. `needs_clarification` 分支（不采集、不分析、不综合）
4. 材料集合规则（尊重筛选；works/singles/统计/综合器同源）
5. 幂等与恢复（同 run 不重复采集、不重复综合）
6. LLM 预算边界（整批 1 次；无自动重试；空材料不调 LLM）
7. agent_trace（记录成功与失败路径；写入失败不影响研究）
8. 异步轮询与超时（running + run_id，不误报失败）
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.module_b_analysis import (  # noqa: E402
    EvidenceRef,
    SingleNoteCommentAnalysis,
)
from app.models.schemas import (  # noqa: E402
    CommentAnalysisSnapshot,
    NoteBundle,
    ResearchTopicsResult,
)
from app.services.research import research_topics_service as svc  # noqa: E402
from app.services.research.research_synthesis import (  # noqa: E402
    ValidatedFinding,
    compute_scope_comment_stats,
    map_to_research_findings,
)


# ── 辅助 ────────────────────────────────────────────────────────────────


def _bundle(
    note_id: str = "n1",
    *,
    body: str = "正文内容",
    comments: List[str] | None = None,
    snapshot: CommentAnalysisSnapshot | None = None,
) -> NoteBundle:
    return NoteBundle(
        note_id=note_id,
        title="标题",
        raw_content=body,
        comments_raw=list(comments if comments is not None else ["评论一"]),
        comment_snapshot=snapshot,
    )


def _snap(*, sources: List[int] | None = None) -> CommentAnalysisSnapshot:
    return CommentAnalysisSnapshot(
        discussion_topic="t",
        consensus="c",
        controversy="v",
        audience_dislikes="d",
        core_viewpoints=["x"],
        sentiment_trend="s",
        golden_quote_sources=list(sources or []),
    )


def _single(
    note_id: str,
    *,
    status: str = "success",
    comments_used: int = 0,
) -> SingleNoteCommentAnalysis:
    return SingleNoteCommentAnalysis(
        note_id=note_id,
        title="标题",
        status=status,
        comments_used=comments_used,
        comments_fetched=0,
    )


def _work(note_id: str = "n1", comments: int = 2):
    from app.services.research.research_synthesis import bundle_to_work

    return bundle_to_work(
        _bundle(note_id, comments=["评论%d" % i for i in range(comments)])
    )


# ── 1. C2 统计语义修正 ─────────────────────────────────────────────────


class TestC2LowerBoundSemantics:
    """S4 有限 Bug Fix：`success + 0` 不被误报为真实零。"""

    def test_success_zero_not_counted_as_real_zero(self):
        """`status=success` 且 `comments_used=0` → **不计入**下界。"""
        works = [_work("n1")]
        singles = [_single("n1", status="success", comments_used=0)]
        stats = compute_scope_comment_stats(works, singles)
        # 全部无法推断 → None（不是 0）
        assert stats["comments_analyzed_lower_bound"] is None

    def test_success_zero_among_known_sums_known_only(self):
        """部分可确认（>0）+ 部分 success+0 → 只算已知之和。"""
        works = [_work("n1"), _work("n2")]
        singles = [
            _single("n1", status="success", comments_used=7),
            _single("n2", status="success", comments_used=0),
        ]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] == 7

    def test_all_unknown_returns_none(self):
        """全部无法推断 → None（**不是 0**）。"""
        works = [_work("n1"), _work("n2")]
        singles = [
            _single("n1", status="skipped", comments_used=0),
            _single("n2", status="failed", comments_used=0),
        ]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] is None

    def test_confirmed_positive_still_works(self):
        """`success` + 正数 → 正常计入（未破坏原语义）。"""
        works = [_work("n1")]
        singles = [_single("n1", status="success", comments_used=5)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] == 5

    def test_no_reconstruction_from_golden_quotes(self):
        """仅凭 `golden_quotes` 非空 **不得**产生正数下界。

        ⚠️ 快照有引文但 `golden_quote_sources` 全空 → 无法推断下界。
        """
        from app.services.research.research_synthesis import snapshot_to_single

        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quotes=["一条真实引文"],
            golden_quote_sources=[],
        )
        b = _bundle("n1", comments=["一条真实引文", "另一条"], snapshot=snap)
        single = snapshot_to_single(b)
        assert single.status == "success"
        assert single.comments_used == 0  # 无法推断
        from app.services.research.research_synthesis import bundle_to_work

        works = [bundle_to_work(b)]
        stats = compute_scope_comment_stats(works, [single])
        assert stats["comments_analyzed_lower_bound"] is None

    def test_comments_shown_unaffected_by_c2(self):
        """C2 修正**不影响** `comments_shown`（展示数与下界是两回事）。"""
        works = [_work("n1", comments=4)]
        singles = [_single("n1", status="success", comments_used=0)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_shown"] == 4
        assert stats["comments_analyzed_lower_bound"] is None


# ── 2. 材料集合解析 ────────────────────────────────────────────────────


class TestMaterialResolution:
    def test_reads_session_material_refs(self):
        session = {
            "material_refs": {
                "note_ids": ["n1", "n2", "n1"],
                "notes": [
                    {"note_id": "n1", "crawl_phase": "exploratory",
                     "selected_for_writing": True},
                ],
            }
        }
        assert svc.resolve_material_note_ids(session) == ["n1", "n2"]

    def test_empty_when_no_material_refs(self):
        assert svc.resolve_material_note_ids({}) == []
        assert svc.resolve_material_note_ids({"material_refs": {}}) == []

    def test_role_markers_preserved(self):
        session = {
            "material_refs": {
                "note_ids": ["n1", "n2"],
                "notes": [
                    {"note_id": "n1", "crawl_phase": "exploratory",
                     "selected_for_writing": True},
                    {"note_id": "n2", "crawl_phase": "targeted",
                     "selected_for_writing": False},
                ],
            }
        }
        markers = svc._role_markers(session)
        assert markers["n1"]["selected_for_writing"] is True
        assert markers["n2"]["crawl_phase"] == "targeted"


# ── 3. 编排层（用 stub 覆盖 session / run / bundle）───────────────────────


class _StubSessionStore:
    """最小 session 存储替身。"""

    def __init__(self, record: Dict[str, Any]):
        self.record = record
        self.patches: List[Dict[str, Any]] = []

    def load_session(self, session_id: str):
        return self.record

    def patch_session(self, session_id: str, patch: Dict[str, Any]):
        self.patches.append(patch)
        for k, v in patch.items():
            if k == "research_topics":
                self.record["research_topics"] = v
            elif k == "research_topics_input_fingerprint":
                self.record["research_topics_input_fingerprint"] = v
            elif k == "research_topics_result_version":
                self.record["research_topics_result_version"] = v
            elif k == "material_refs":
                self.record["material_refs"] = v
            elif k == "active_run_id":
                self.record["active_run_id"] = v
            elif k == "research_authorization":
                self.record["research_authorization"] = v
            elif k == "research_task_id":
                self.record["research_task_id"] = v
            elif k == "append_run_id":
                runs = list(self.record.get("run_ids") or [])
                if v and v not in runs:
                    runs.append(v)
                self.record["run_ids"] = runs
                self.record["active_run_id"] = v
        return self.record


class _StubRunStore:
    """最小 run 存储替身。"""

    def __init__(self, status: str = "done"):
        self.status = status
        self.calls = 0

    def load_run(self, run_id: str):
        self.calls += 1
        return {"run_id": run_id, "status": self.status}


@pytest.fixture
def patched(monkeypatch):
    """替换 session_store。

    ⚠️ **不**自动 patch `_load_materials` / `_ensure_comment_snapshots` ——
    由各测试自行决定，避免 fixture 覆盖测试自己的 stub。
    """
    from app.services.research import session_store as real_session_store

    state: Dict[str, Any] = {}

    def _install_session(record: Dict[str, Any], *, authorized: bool = True):
        """安装一个 Session。

        ⚠️ **S8 批次 2**：默认**已授权** —— 否则 `run_research()` 会在
        授权闸门直接返回 `not_authorized`，测不到真正的编排逻辑。
        需要测「未授权」的场景时传 `authorized=False`。
        """
        if authorized and not record.get("research_authorization"):
            record = dict(record)
            record["research_authorization"] = {
                "granted": True,
                "task_id": "task_test",
                "authorized_run_id": "",
                "material_mode": "",
                "source": "test",
            }
        stub = _StubSessionStore(record)
        monkeypatch.setattr(real_session_store, "load_session", stub.load_session)
        monkeypatch.setattr(real_session_store, "patch_session", stub.patch_session)
        state["session"] = stub
        return stub

    state["_install_session"] = _install_session
    yield state
    for key in ("session", "llm_calls", "crawl_calls", "run_store"):
        state.pop(key, None)


class _StubLLM:
    """综合器 LLM 替身（记录调用次数）。"""

    def __init__(self):
        self.calls = 0

    def invoke(self, *args: Any, **kwargs: Any):
        self.calls += 1
        raise AssertionError("stub LLM 不应被真正调用（需用 monkeypatch 拦截 synthesize）")


# ── 4. needs_clarification 分支 ────────────────────────────────────────


class TestNeedsClarification:
    def test_does_not_trigger_crawl_analysis_or_synthesis(
        self, patched, monkeypatch
    ):
        calls = {"crawl": 0, "enrich": 0, "synth": 0}

        async def _fake_crawl(*a, **k):
            calls["crawl"] += 1
            return None, None

        def _fake_enrich(*a, **k):
            calls["enrich"] += 1
            return {}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {}, ""

        monkeypatch.setattr(svc, "_start_crawl", _fake_crawl)
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", _fake_enrich)
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )

        stub = patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {
                "status": "needs_clarification",
                "clarifying_question": "你想看哪个方向？",
                "material_mode": "reuse",
            },
            "material_refs": {"note_ids": ["n1"]},
        })

        out = asyncio.run(svc.run_research("s1"))
        assert out["status"] == "needs_clarification"
        assert out["clarifying_question"] == "你想看哪个方向？"
        assert out["research_topics"] is None
        assert calls["crawl"] == 0
        assert calls["enrich"] == 0
        assert calls["synth"] == 0
        # trace 记录该路径
        assert out["agent_trace"]["path"] == "needs_clarification"
        assert out["agent_trace"]["synthesis"]["called"] is False
    def test_does_not_write_research_topics_to_session(self, patched):
        stub = patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {
                "status": "needs_clarification",
                "clarifying_question": "？",
                "material_mode": "reuse",
            },
            "material_refs": {"note_ids": ["n1"]},
        })
        asyncio.run(svc.run_research("s1"))
        assert all("research_topics" not in p for p in stub.patches)


# ── 5. 幂等与恢复 ──────────────────────────────────────────────────────


class TestIdempotency:
    def test_existing_result_reused_without_synthesis(self, patched, monkeypatch):
        """session 已有 `research_topics` → 直接复用，**不重复综合**。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
            "research_topics": {"summary": "已有结果", "findings": []},
            # ⚠️ 指纹必须与当前输入一致，否则**不会**复用（见下方失效测试）
            "research_topics_input_fingerprint": svc._input_fingerprint(
                {
                    "research_brief": {"status": "ready", "material_mode": "reuse"},
                    "material_refs": {"note_ids": ["n1"]},
                },
                ["n1"],
            ),
        })
        out = asyncio.run(svc.run_research("s1"))
        assert out["status"] == "done"
        assert out["research_topics"]["summary"] == "已有结果"
        assert calls["synth"] == 0
        assert out["agent_trace"]["synthesis"]["called"] is False
        assert out["agent_trace"]["path"] == "reused_existing_result"

    def test_synthesis_parse_error_not_idempotent_same_task(self, patched, monkeypatch):
        """综合失败结果不得被同任务幂等短路 ⇒ 重试必须真正再综合。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return (
                [],
                {"llm_called": True, "parse_error": None},
                "重试后的概括",
            )

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
            "first_round": False,
            "intent_pack": {
                "confirmed_title": "测方向",
                "creation_commit_task_id": "rt_retry",
            },
            "research_authorization": {
                "granted": True,
                "task_id": "rt_retry",
                "authorized_run_id": "",
            },
            "research_topics": {
                "summary": "本次研究未生成总体概括，请直接查看下方各条研究发现。",
                "findings": [],
                "degraded": [
                    "synthesis_parse_error:OpenAIConnectionError: Connection error."
                ],
            },
            # 即便误写了产出任务，失败结果也不得短路
            "research_topics_task_id": "rt_retry",
        })
        out = asyncio.run(svc.run_research("s1", task_id="rt_retry"))
        assert calls["synth"] == 1
        assert out["agent_trace"]["path"] != "idempotent_same_task"
        assert out["research_topics"]["summary"] == "重试后的概括"

    def test_active_run_reused_not_recrawled(self, patched, monkeypatch):
        """`active_run_id` 存在 → **接上同一 run**，不重新采集。"""
        calls = {"crawl": 0}

        async def _fake_crawl(*a, **k):
            calls["crawl"] += 1
            return "run_new", None

        monkeypatch.setattr(svc, "_start_crawl", _fake_crawl)
        monkeypatch.setattr(
            svc, "_await_run", _fake_await("done")
        )
        monkeypatch.setattr(svc, "_sync_run_materials", _fake_sync())
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            svc, "_load_materials", lambda ids: ([], [], [])
        )

        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {
                "status": "ready",
                "material_mode": "new_crawl",
                "search_keywords": ["关键词"],
            },
            "material_refs": {"note_ids": []},
            "active_run_id": "run_existing",
            "run_ids": ["run_existing"],
        })
        out = asyncio.run(svc.run_research("s1"))
        assert calls["crawl"] == 0  # 未重新采集
        assert out["run_id"] == "run_existing"


def _fake_await(status: str):
    async def _await(run_id, *, timeout_sec=0.0):
        return status, {"run_id": run_id, "status": status}

    return _await


def _fake_crawl_ok(run_id: str = "run_1"):
    """采集启动成功（stub）。"""

    async def _start(session, *, crawl_fn=None):
        return run_id, None

    return _start


def _fake_sync():
    async def _sync(session_id, run_id):
        return []

    return _sync


# ── 6. 异步轮询与超时 ──────────────────────────────────────────────────


class TestAwaitRun:
    def test_returns_terminal_status(self, monkeypatch):
        stub = _StubRunStore("done")
        monkeypatch.setattr(
            "app.services.research.run_store.load_run", stub.load_run
        )
        status, rec = asyncio.run(svc._await_run("r1", timeout_sec=5))
        assert status == "done"
        assert rec["run_id"] == "r1"
    def test_timeout_returns_running_not_failed(self, monkeypatch):
        """超时但仍在跑 → `running`（**不是** failed）。"""
        stub = _StubRunStore("running")
        monkeypatch.setattr(
            "app.services.research.run_store.load_run", stub.load_run
        )
        monkeypatch.setattr(svc, "POLL_INTERVAL_SEC", 0.01)
        status, rec = asyncio.run(svc._await_run("r1", timeout_sec=0.05))
        assert status == "running"
        assert rec["status"] == "running"
    def test_uses_async_sleep_not_blocking(self, monkeypatch):
        """轮询必须 `await asyncio.sleep`（**不**阻塞事件循环）。"""
        seen = []

        async def _fake_sleep(_sec):
            seen.append(_sec)

        monkeypatch.setattr(svc.asyncio, "sleep", _fake_sleep)
        monkeypatch.setattr(
            "app.services.research.run_store.load_run",
            lambda rid: {"status": "running"},
        )
        asyncio.run(svc._await_run("r1", timeout_sec=0.2))
        assert seen, "轮询未使用 asyncio.sleep"
    def test_timeout_upper_bound_covers_crawl_budget(self):
        """轮询上限必须覆盖采集墙钟预算（600 秒）。"""
        from app.services.research.opencli_limits import (
            OPENCLI_DEEP_FETCH_WALL_SEC,
        )

        assert svc.AWAIT_RUN_TIMEOUT_SEC >= OPENCLI_DEEP_FETCH_WALL_SEC


# ── 5.1 结果失效机制（输入指纹）─────────────────────────────────────


class TestResultInvalidation:
    """旧研究结果的**输入指纹**失效机制。

    ⚠️ 审查要点：幂等**不能**只看「有没有 research_topics」——
    用户补充材料 / 改研究需求后，旧结果不对应当前输入，
    直接返回会让用户永远看到旧结论。
    """

    def _session(self, note_ids, brief=None, fp_note_ids=None, summary="旧结果"):
        brief = brief or {"status": "ready", "material_mode": "reuse"}
        refs = {"note_ids": note_ids}
        fp = svc._input_fingerprint(
            {"research_brief": brief, "material_refs": refs},
            fp_note_ids if fp_note_ids is not None else note_ids,
        )
        return {
            "research_session_id": "s1",
            "research_brief": brief,
            "material_refs": refs,
            "research_topics": {"summary": summary, "findings": []},
            "research_topics_input_fingerprint": fp,
        }

    def test_material_set_change_invalidates_old_result(self, patched, monkeypatch):
        """⚠️ **核心测试**：旧结果存在 → 材料集合变化 → **不能**返回旧结果。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            svc, "_load_materials", lambda ids: ([_work(ids[0])], [], [])
        )

        # 旧结果基于 ["n1"]；现在材料变成 ["n1", "n2"]
        session = self._session(["n1", "n2"], fp_note_ids=["n1"])
        # ⚠️ 先捕获旧指纹 —— session 是可变 dict，跑完后会被写回新指纹
        old_fp = session["research_topics_input_fingerprint"]
        patched["_install_session"](session)

        out = asyncio.run(svc.run_research("s1"))
        # 必须重新综合，不得返回旧结果
        assert calls["synth"] == 1
        assert out["agent_trace"]["path"] == "reuse"
        assert out["agent_trace"]["synthesis"]["called"] is True
        assert out["agent_trace"]["input_fingerprint"] != old_fp

    def test_brief_change_invalidates_old_result(self, patched, monkeypatch):
        """研究需求变化 → 旧结果失效 → 重新综合。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))

        old_brief = {"status": "ready", "material_mode": "reuse", "task_goal": "旧目标"}
        new_brief = {"status": "ready", "material_mode": "reuse", "task_goal": "新目标"}
        session = self._session(["n1"], brief=old_brief)
        session["research_brief"] = new_brief
        patched["_install_session"](session)

        out = asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 1
        assert out["agent_trace"]["synthesis"]["called"] is True

    def test_material_mode_change_invalidates_old_result(self, patched, monkeypatch):
        """`material_mode` 变化 → 指纹不同 → 旧结果不再被视为有效。

        ⚠️ 本测试**只验指纹层**（不跑完整流程）：
        `reuse_then_supplement` 会走采集分支，那是另一条路径的测试。
        """
        old_brief = {"status": "ready", "material_mode": "reuse"}
        new_brief = {"status": "ready", "material_mode": "reuse_then_supplement"}
        base = {"material_refs": {"note_ids": ["n1"]}}
        old_fp = svc._input_fingerprint(
            {"research_brief": old_brief, **base}, ["n1"]
        )
        new_fp = svc._input_fingerprint(
            {"research_brief": new_brief, **base}, ["n1"]
        )
        assert old_fp != new_fp

    def test_material_mode_change_triggers_resynthesis(self, patched, monkeypatch):
        """`material_mode` 变化 → 重新综合（采集分支已 mock）。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        # ⚠️ mock 采集：提交一个已完成 run
        monkeypatch.setattr(svc, "_start_crawl", _fake_crawl_ok())
        monkeypatch.setattr(svc, "_await_run", _fake_await("done"))
        monkeypatch.setattr(svc, "_sync_run_materials", _fake_sync())

        old_brief = {"status": "ready", "material_mode": "reuse"}
        session = self._session(["n1"], brief=old_brief)
        session["research_brief"] = {
            "status": "ready",
            "material_mode": "reuse_then_supplement",
            "search_keywords": ["关键词"],
        }
        patched["_install_session"](session)

        out = asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 1
        assert out["agent_trace"]["synthesis"]["called"] is True

    def test_unchanged_input_still_reuses_old_result(self, patched, monkeypatch):
        """输入**完全没变** → 仍复用旧结果（不重复消耗 LLM）。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        patched["_install_session"](self._session(["n1"]))

        out = asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 0
        assert out["agent_trace"]["path"] == "reused_existing_result"

    def test_legacy_session_without_fingerprint_gets_resynthesized(
        self, patched, monkeypatch
    ):
        """历史 session（无指纹）→ 视为输入未知 → 重新综合（安全默认）。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
            "research_topics": {"summary": "历史结果", "findings": []},
            # ⚠️ 无指纹
        })
        out = asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 1
        assert out["agent_trace"]["synthesis"]["called"] is True

    def test_new_fingerprint_written_back_to_session(self, patched, monkeypatch):
        """综合完成后必须写回新指纹（否则下次永远重新综合）。"""
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        stub = patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
        })
        asyncio.run(svc.run_research("s1"))
        fps = [
            p.get("research_topics_input_fingerprint")
            for p in stub.patches
            if "research_topics_input_fingerprint" in p
        ]
        assert fps and fps[0]

    def test_fingerprint_is_stable_for_same_input(self):
        """同一输入 → 同一指纹（必须稳定，否则永远无法复用）。"""
        session = {
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1", "n2"]},
        }
        a = svc._input_fingerprint(session, ["n1", "n2"])
        b = svc._input_fingerprint(session, ["n1", "n2"])
        assert a == b

    def test_fingerprint_differs_when_note_ids_differ(self):
        session = {
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
        }
        assert svc._input_fingerprint(session, ["n1"]) != svc._input_fingerprint(
            session, ["n1", "n2"]
        )


# ── 7. LLM 预算边界 ────────────────────────────────────────────────────


class TestLLMBudget:
    def test_empty_materials_no_llm_call(self, patched, monkeypatch):
        """零材料 → **不创建 LLM**、不调用综合器。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": []},
        })
        out = asyncio.run(svc.run_research("s1"))
        assert out["status"] == "empty"
        assert calls["synth"] == 0
        assert out["agent_trace"]["synthesis"]["called"] is False
    def test_synthesis_called_once_for_whole_batch(self, patched, monkeypatch):
        """整批材料 → 综合器**恰好 1 次**（不逐篇）。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            svc, "_load_materials", lambda ids: ([_work("n1"), _work("n2")], [], [])
        )
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1", "n2"]},
        })
        out = asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 1
        assert out["status"] == "done"
    def test_no_auto_retry_on_llm_failure(self, patched, monkeypatch):
        """综合器失败 → **不自动重试**（不消耗额外额度），返回降级。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": "boom"}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
        })
        out = asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 1  # 未重试
        assert out["status"] == "done"
        assert out["research_topics"]["degraded"]  # 有降级记录
        # 不虚构发现
        assert out["research_topics"]["findings"] == []


# ── 8. agent_trace ─────────────────────────────────────────────────────


class TestAgentTrace:
    def test_trace_written_to_debug_json(self, patched, monkeypatch, tmp_path):
        """trace 落到 `data/debug/research_traces/`（测试用 tmp_path 替换）。"""
        monkeypatch.setattr(svc, "TRACE_DIR", tmp_path)
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
        })
        asyncio.run(svc.run_research("s1"))
        path = tmp_path / "s1.json"
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["session_id"] == "s1"
        assert data["path"] == "reuse"
    def test_trace_contains_no_content_or_prompt(self, patched, monkeypatch, tmp_path):
        """trace **不含**评论/正文/Prompt/LLM 原始输出。"""
        monkeypatch.setattr(svc, "TRACE_DIR", tmp_path)
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
        })
        asyncio.run(svc.run_research("s1"))
        raw = (tmp_path / "s1.json").read_text(encoding="utf-8")
        assert "评论0" not in raw
        assert "正文内容" not in raw
        assert "prompt" not in raw.lower()
    def test_trace_write_failure_does_not_fail_research(
        self, patched, monkeypatch
    ):
        """trace 写入抛异常 → **研究仍成功**（best-effort）。"""
        def _boom(session_id, trace):
            raise OSError("磁盘满了")

        monkeypatch.setattr(svc, "_write_trace", _boom)
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
        })
        out = asyncio.run(svc.run_research("s1"))
        assert out["status"] == "done"
        assert out["research_topics"] is not None

    def test_trace_records_failure_path(self, patched, monkeypatch, tmp_path):
        """失败路径也要留 trace（记录失败环节与原因）。"""
        monkeypatch.setattr(svc, "TRACE_DIR", tmp_path)
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": "boom"}, ""),
        )
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1"]},
        })
        out = asyncio.run(svc.run_research("s1"))
        assert out["status"] == "done"
        synth = out["agent_trace"]["synthesis"]
        assert synth["called"] is True
        assert synth["success"] is False
        assert synth["error"] == "boom"
        # trace 已落盘
        assert (tmp_path / "s1.json").exists()


# ── 9. 材料集合一致性 ──────────────────────────────────────────────────


class TestSetConsistency:
    def test_works_singles_shared_with_stats_and_synthesis(
        self, patched, monkeypatch
    ):
        """`works` / `singles` / 统计 / 综合器输入**完全一致**。"""
        captured: Dict[str, Any] = {}

        def _fake_synth(*, works, singles, allowed_note_ids, created_at, llm=None, **k):
            captured["works"] = list(works)
            captured["singles"] = list(singles)
            captured["allowed"] = set(allowed_note_ids)
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})

        works = [_work("n1"), _work("n2")]
        singles = [_single("n1", status="success", comments_used=3)]
        monkeypatch.setattr(svc, "_load_materials", lambda ids: (works, singles, []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1", "n2"]},
        })
        out = asyncio.run(svc.run_research("s1"))
        assert [w.note_id for w in captured["works"]] == ["n1", "n2"]
        assert [s.note_id for s in captured["singles"]] == ["n1"]
        assert captured["allowed"] == {"n1", "n2"}
        # 统计用的是同一份
        stats = compute_scope_comment_stats(works, singles)
        assert out["research_topics"]["scope"]["comments_shown"] == stats["comments_shown"]
    def test_load_failed_note_excluded_from_all_counts(
        self, patched, monkeypatch
    ):
        """加载失败的篇**不计入**任何统计。"""
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )
        works = [_work("n1")]
        monkeypatch.setattr(
            svc, "_load_materials", lambda ids: (works, [], ["n_missing"])
        )
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {"note_ids": ["n1", "n_missing"]},
        })
        out = asyncio.run(svc.run_research("s1"))
        trace = out["agent_trace"]["materials"]
        assert trace["loaded_ok"] == 1
        assert trace["load_failed"] == 1
        assert out["research_topics"]["scope"]["notes_used"] == 1
    def test_research_materials_include_unselected_for_writing(
        self, patched, monkeypatch
    ):
        """`selected_for_writing=False` 的材料**仍参与研究**。

        ⚠️ 「未选入创作」**不等于**「排除研究」。
        """
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        patched["_install_session"]({
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse"},
            "material_refs": {
                "note_ids": ["n1"],
                "notes": [
                    {"note_id": "n1", "crawl_phase": "exploratory",
                     "selected_for_writing": False},
                ],
            },
        })
        out = asyncio.run(svc.run_research("s1"))
        assert out["status"] == "done"
        assert out["research_topics"]["scope"]["notes_used"] == 1
        # 角色标记仍被记录
        markers = out["agent_trace"]["materials"]["role_markers"]
        assert markers["n1"]["selected_for_writing"] is False


# ── 10. 回归：映射层不受影响 ───────────────────────────────────────────


class TestMappingUnaffected:
    def test_map_to_research_findings_still_works(self):
        f = ValidatedFinding(
            title="t",
            observation="o",
            why="w",
            kind="observation",
            note_ids=["n1"],
            supporting=[
                EvidenceRef(
                    note_id="n1", kind="comment", comment_id=None,
                    excerpt="e1", source="research_bundle", verified=True,
                    evidence_id="ev_01",
                )
            ],
            counter=[],
            claims=[],
            limitations="",
            unverifiable=False,
            claims_coverage_passed=True,
            claims_coverage_notes=[],
            evidence_reject_notes=[],
        )
        out = map_to_research_findings([f])
        assert len(out) == 1
        assert out[0].supporting_evidence_count == 1

# ── S6：结果版本（result_version）─────────────────────────────────────


class TestS6ResultVersion:
    """S6：每次真正产生新结果都生成**新的随机不透明令牌**。

    ⚠️ 复用同一结果时**不得**换版本 —— 内容没变，换版本会让用户的确认白白失效。
    """

    def _install(self, patched, session):
        return patched["_install_session"](session)

    def _reuse_session(self, **extra):
        """准备一个「可复用旧结果」的 Session（指纹与输入一致）。"""
        brief = {"status": "ready", "material_mode": "reuse"}
        refs = {"note_ids": ["n1"]}
        fp = svc._input_fingerprint(
            {"research_brief": brief, "material_refs": refs}, ["n1"]
        )
        rec = {
            "research_session_id": "s1",
            "research_brief": brief,
            "material_refs": refs,
            "research_topics": {"summary": "已有结果", "findings": []},
            "research_topics_input_fingerprint": fp,
        }
        rec.update(extra)
        return rec

    def test_public_fingerprint_wrapper_matches_private(self):
        """公开封装必须与内部计算**完全一致**（永不漂移）。"""
        brief = {"status": "ready", "material_mode": "reuse", "task_goal": "g"}
        refs = {"note_ids": ["n1", "n2"]}
        session = {"research_brief": brief, "material_refs": refs}
        expected = svc._input_fingerprint(session, ["n1", "n2"])
        assert svc.compute_current_input_fingerprint(session) == expected

    def test_public_fingerprint_changes_with_material_set(self):
        a = {"research_brief": {"status": "ready"}, "material_refs": {"note_ids": ["n1"]}}
        b = {"research_brief": {"status": "ready"}, "material_refs": {"note_ids": ["n1", "n2"]}}
        assert svc.compute_current_input_fingerprint(a) != svc.compute_current_input_fingerprint(b)

    def test_reused_result_keeps_existing_version(self, patched, monkeypatch):
        """⚠️ 复用旧结果 → **不生成新版本**，也不清空选择。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        stub = self._install(
            patched,
            self._reuse_session(
                research_topics_result_version="V_EXISTING",
                research_findings_selection={"selections": [{"finding_id": "rf_01"}]},
            ),
        )
        out = asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 0
        assert out["agent_trace"]["path"] == "reused_existing_result"
        # 版本未被改动
        assert stub.record.get("research_topics_result_version") == "V_EXISTING"
        # 选择未被清空
        assert stub.record.get("research_findings_selection") is not None

    def test_new_result_gets_new_version_even_with_same_input(self, patched, monkeypatch):
        """⚠️ 同输入**重新研究**并产生新结果 → **新版本**。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))
        # 旧结果指纹**不匹配**当前输入 → 强制重新综合
        session = self._reuse_session()
        session["research_topics_input_fingerprint"] = "fp_STALE"
        session["research_topics_result_version"] = "V_OLD"
        stub = self._install(patched, session)

        asyncio.run(svc.run_research("s1"))
        assert calls["synth"] == 1
        new_version = stub.record.get("research_topics_result_version")
        assert new_version
        assert new_version != "V_OLD"

    def test_version_is_random_not_derived_from_fingerprint(self, patched, monkeypatch):
        """版本必须是**随机**的，不能是指纹的派生值。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))

        versions = []
        for i in range(2):
            session = self._reuse_session()
            session["research_topics_input_fingerprint"] = f"fp_STALE_{i}"
            stub = self._install(patched, session)
            asyncio.run(svc.run_research("s1"))
            versions.append(stub.record.get("research_topics_result_version"))

        assert all(versions)
        assert versions[0] != versions[1]

    def test_result_fingerprint_and_version_written_together(self, patched, monkeypatch):
        """结果 + 指纹 + 版本在**同一次** patch 调用中写入（原子）。"""
        calls = {"synth": 0}

        def _fake_synth(*a, **k):
            calls["synth"] += 1
            return [], {"llm_called": True, "parse_error": None}, ""

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings", _fake_synth
        )
        monkeypatch.setattr(svc, "_ensure_comment_snapshots", lambda *a, **k: {})
        monkeypatch.setattr(svc, "_load_materials", lambda ids: ([_work("n1")], [], []))

        session = self._reuse_session()
        session["research_topics_input_fingerprint"] = "fp_STALE"
        stub = self._install(patched, session)

        asyncio.run(svc.run_research("s1"))

        # 找到那一次同时含三者的 patch
        triple = [
            p
            for p in stub.patches
            if "research_topics" in p
            and "research_topics_input_fingerprint" in p
            and "research_topics_result_version" in p
        ]
        assert triple, "结果/指纹/版本必须在同一次 patch 中写入"
