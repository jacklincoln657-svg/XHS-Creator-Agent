# -*- coding: utf-8 -*-
"""S8 批次 3：统一补充研究闭环（补采）。

## 覆盖的验收场景（对应批次 3 指令 §三）

| 场景 | 期望 |
|---|---|
| 没有用户确认时 | **不发生**补采 |
| 用户确认后 | **再次调用**才执行补采 |
| 补采关键词 | 能正确进入采集流程（M4 回落） |
| 补采关键词 ↔ 研究结果版本 | 正确关联（M6 / P1） |
| 单轮补采上限 | **由后端实际执行**（§6.4） |
| 批次 2 的授权 / run 归属语义 | **不被破坏** |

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

from app.services.research import research_supplement as sup_mod  # noqa: E402
from app.services.research import research_topics_service as svc  # noqa: E402


# ── 辅助 ────────────────────────────────────────────────────────────────


class _StubSessionStore:
    """最小 session 存储替身（支持批次 2/3 的字段）。"""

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
                "research_supplement",
                "research_supplement_rounds",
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
    return {
        "granted": granted,
        "task_id": task_id,
        "authorized_run_id": run_id,
        "authorized_run_task_id": (task_id if run_id else "") if run_owner is None else run_owner,
        "material_mode": "",
        "source": "test",
    }


@pytest.fixture
def env(monkeypatch):
    """安装 stub 环境，返回计数句柄。

    ⚠️ `crawl_kwargs` 记录每次 `_start_crawl` 收到的**关键词** ——
    这是 P2 / P4 的核心断言点。
    """
    from app.services.research import session_store as real_session_store

    calls = {"crawl": 0, "synth": 0, "await_run": 0}
    calls["crawl_kwargs"] = []

    def _install(record: Dict[str, Any]):
        stub = _StubSessionStore(record)
        monkeypatch.setattr(real_session_store, "load_session", stub.load_session)
        monkeypatch.setattr(real_session_store, "patch_session", stub.patch_session)
        return stub

    async def _fake_crawl(session, *, crawl_fn=None, keywords_override=None, detail_out=None):
        calls["crawl"] += 1
        calls["crawl_kwargs"].append(list(keywords_override or []))
        # ⚠️ S8 批次 4：`_start_crawl` 新增 `detail_out` 输出参数
        #    （记录真实的门禁/关键词来源，供 trace 使用）。
        if detail_out is not None:
            detail_out["gate"] = {
                "stage": "retrieval_allowed",
                "passed": True,
                "brief_status": "ready",
            }
            detail_out["keyword_source"] = "research_brief"
            detail_out["keywords"] = list(keywords_override or [])
        return "run_supplement", None

    async def _fake_await(run_id, *, timeout_sec=0.0):
        calls["await_run"] += 1
        return "done", {"run_id": run_id, "status": "done"}

    async def _fake_sync(session_id, run_id):
        return []

    def _fake_synth(*a, **k):
        calls["synth"] += 1
        return [], {"llm_called": True, "parse_error": None}, ""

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


def _session(mode="reuse_then_supplement", note_ids=None, **extra):
    """构造 session 替身（含批次 3 的 `intent_pack.targeted_keywords`）。

    ⚠️ **S8 批次 4.5 · M2-g**：默认带 `confirmed_title`（已确认方向）。

    **为什么**：批次 3 / 批次 4 的这些用例测的都是**第二轮**场景
    （定向研究、补采闭环、trace 区分），
    而 M2-g 的守卫判据是「**没有已确认方向 ⇒ 第一轮 ⇒ 不做正式综合**」
    ⇒ session 替身必须表达「这是第二轮」。

    ⚠️ 需要「第一轮」语义的用例应显式传 `confirmed_title=None`。
    """
    sess = {
        "research_session_id": "s1",
        "research_brief": {"status": "ready", "material_mode": mode},
        "material_refs": {"note_ids": list(note_ids or [])},
        "research_authorization": _auth(),
        "research_task_id": "task_1",
        # ⚠️ 第二轮场景 ⇒ 已有确认方向（批次 4.5 · M2-g 守卫的放行条件）
        "intent_pack": {
            "targeted_keywords": ["狐狸 妹妹", "狐狸 女教师"],
            "confirmed_title": "狐狸形象的角色动机",
        },
    }
    sess.update(extra)
    return sess


# ── 1. 关键词来源唯一（P2 / P4）────────────────────────────────────────


class TestKeywordSource:
    def test_keywords_come_from_intent_pack_only(self):
        """⚠️ 关键词**只**来自持久化的 `intent_pack.targeted_keywords`。"""
        sess = {"intent_pack": {"targeted_keywords": ["a", "b", "a", ""]}}
        assert sup_mod.resolve_supplement_keywords(sess) == ["a", "b"]

    def test_no_keywords_returns_empty(self):
        assert sup_mod.resolve_supplement_keywords({}) == []
        assert sup_mod.resolve_supplement_keywords({"intent_pack": {}}) == []

    def test_llm_suggested_query_is_not_a_source(self):
        """⚠️ `suggested_supplement_query`（单串）**不是**执行依据。"""
        sess = {
            "intent_pack": {},
            "suggested_supplement_query": "狐狸 妹妹",
        }
        assert sup_mod.resolve_supplement_keywords(sess) == []


# ── 2. 未确认 ⇒ 不补采 ─────────────────────────────────────────────────


class TestNoConfirmationNoCrawl:
    def test_initial_research_does_not_crawl(self, env):
        """⚠️ 初次研究 ⇒ **0** 次采集（M9 / 批次 3 延续）。"""
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1"))

        assert env["calls"]["crawl"] == 0, "未确认时不得采集"
        assert out["status"] == "done"

    def test_confirm_flag_without_proposal_is_rejected(self, env):
        """⚠️ 没有待确认建议 ⇒ 补采请求被拒（**不静默降级**）。"""
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        env["install"](sess)

        out = asyncio.run(
            svc.run_research("s1", supplement_confirmed=True)
        )

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"
        assert "待确认" in (out["error"] or "")

    def test_stale_proposal_is_rejected(self, env):
        """⚠️ 研究结果已更新 ⇒ 旧建议**不得**执行（V3e / P1）。"""
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        sess["research_supplement"] = {
            "status": "stale",
            "keywords": ["狐狸 妹妹"],
            "result_version": "V_old",
            "task_id": "task_1",
        }
        sess["research_topics_result_version"] = "V_new"
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", supplement_confirmed=True))

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"


# ── 3. 确认后 ⇒ 补采执行 ───────────────────────────────────────────────


class TestConfirmedSupplement:
    def _proposal_sess(self, **extra):
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        sess["research_topics_result_version"] = "V1"
        sess["research_supplement"] = {
            "status": "pending",
            "keywords": ["狐狸 妹妹", "狐狸 女教师"],
            "result_version": "V1",
            "task_id": "task_1",
        }
        sess.update(extra)
        return sess

    def test_confirmed_supplement_crawls_once(self, env):
        """⚠️ 用户确认后 ⇒ 补采**恰好 1** 次。"""
        sess = self._proposal_sess()
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1", task_id="task_1", supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 1, "确认后必须补采一次"
        assert out["status"] == "done"

    def test_executed_keywords_equal_user_seen_keywords(self, env):
        """⚠️ **P2 / P4**：执行的关键词 == 用户看到的（持久化那一份）。"""
        sess = self._proposal_sess()
        env["install"](sess)

        asyncio.run(
            svc.run_research(
                "s1", task_id="task_1", supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl_kwargs"] == [
            ["狐狸 妹妹", "狐狸 女教师"]
        ], "执行的关键词必须与用户看到的完全相同"

    def test_supplement_marked_done_and_rounds_incremented(self, env):
        """⚠️ 补采完成 ⇒ 建议标记 done + 轮数 +1。"""
        sess = self._proposal_sess()
        env["install"](sess)

        asyncio.run(
            svc.run_research(
                "s1", task_id="task_1", supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert sess["research_supplement"]["status"] == "done"
        assert sess["research_supplement"]["run_id"] == "run_supplement"
        assert sess["research_supplement_rounds"] == 1

    def test_version_mismatch_is_rejected(self, env):
        """⚠️ 确认的版本 ≠ 当前版本 ⇒ 拒绝补采（P1）。"""
        sess = self._proposal_sess()
        sess["research_topics_result_version"] = "V2"
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1", task_id="task_1", supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"

    def test_task_mismatch_is_rejected(self, env):
        """⚠️ 建议属于别的任务（重新授权后）⇒ 拒绝（P1）。"""
        sess = self._proposal_sess()
        sess["research_authorization"] = _auth(task_id="task_2")
        sess["research_task_id"] = "task_2"
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1", task_id="task_2", supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"


# ── 4. 幂等（P3）────────────────────────────────────────────────────────


class TestSupplementIdempotency:
    def test_repeated_confirm_does_not_crawl_twice(self, env):
        """⚠️ 重复提交 ⇒ **不**启动第二次补采（P3）。"""
        sess = {
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse_then_supplement"},
            "material_refs": {"note_ids": ["n1"]},
            "research_authorization": _auth(),
            "research_task_id": "task_1",
            "intent_pack": {"targeted_keywords": ["狐狸 妹妹"]},
            "research_topics_result_version": "V1",
            "research_supplement": {
                "status": "done",
                "run_id": "run_supplement",
                "keywords": ["狐狸 妹妹"],
                "result_version": "V1",
                "task_id": "task_1",
            },
            "research_supplement_rounds": 1,
            "research_topics": {"summary": "旧结果", "findings": []},
            "research_topics_task_id": "task_1",
        }
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1", task_id="task_1", supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0, "重复确认不得再次采集"
        assert out["status"] == "done"
        assert out["research_topics"]["summary"] == "旧结果"

    def test_already_done_helper(self):
        sess = {
            "research_supplement": {
                "status": "done",
                "run_id": "r1",
                "task_id": "t1",
            }
        }
        assert sup_mod.supplement_already_done(sess, task_id="t1") is True
        assert sup_mod.supplement_already_done(sess, task_id="t2") is False

    def test_pending_is_not_already_done(self):
        sess = {"research_supplement": {"status": "pending", "run_id": "r1"}}
        assert sup_mod.supplement_already_done(sess, task_id="t1") is False


# ── 5. 单轮补采上限（§6.4，后端执行）──────────────────────────────────


class TestSupplementRoundLimit:
    def test_second_supplement_is_rejected(self, env):
        """⚠️ 已补采过一次 ⇒ 第二次请求被拒（**后端**限制）。"""
        sess = {
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse_then_supplement"},
            "material_refs": {"note_ids": ["n1"]},
            "research_authorization": _auth(),
            "research_task_id": "task_1",
            "intent_pack": {"targeted_keywords": ["狐狸 妹妹"]},
            "research_topics_result_version": "V1",
            "research_supplement": {
                "status": "pending",
                "keywords": ["狐狸 妹妹"],
                "result_version": "V1",
                "task_id": "task_1",
            },
            "research_supplement_rounds": 1,
        }
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1", task_id="task_1", supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0, "单轮上限后不得再采集"
        assert out["status"] == "supplement_rejected"
        assert "补采过一次" in (out["error"] or "")

    def test_round_limit_helper(self):
        assert sup_mod.supplement_round_limit_reached(
            {"research_supplement_rounds": 1}
        ) is True
        assert sup_mod.supplement_round_limit_reached(
            {"research_supplement_rounds": 0}
        ) is False
        assert sup_mod.supplement_round_limit_reached({}) is False

    def test_max_rounds_constant(self):
        assert sup_mod.MAX_SUPPLEMENT_ROUNDS == 1


# ── 6. M4：关键词回落 ───────────────────────────────────────────────────


class TestKeywordFallback:
    def test_falls_back_to_targeted_keywords(self, monkeypatch):
        """⚠️ brief 没词 ⇒ 回落读 `intent_pack.targeted_keywords`（M4）。"""
        captured = {}

        def _fake_submit(request, *, crawl_fn=None):
            captured["keywords"] = list(request.keywords or [])
            captured["brief_kws"] = list(
                (request.research_brief.search_keywords if request.research_brief else [])
            )
            return {"run_id": "r1"}

        monkeypatch.setattr(
            "app.services.research.run_executor.submit_crawl_run", _fake_submit
        )

        sess = _session("new_crawl", note_ids=[])
        sess["research_brief"] = {
            "status": "ready",
            "subject": "狐狸这个角色",
            "material_mode": "new_crawl",
        }
        sess["intent_pack"] = {"targeted_keywords": ["狐狸 妹妹"]}

        run_id, err = asyncio.run(svc._start_crawl(sess))

        assert err is None
        assert run_id == "r1"
        assert captured["keywords"] == ["狐狸 妹妹"]
        # ⚠️ **P4 关键**：词必须**同时**写进 brief ——
        #    否则 `apply_brief_keywords_to_request` 会用空词覆盖掉请求里的词。
        assert captured["brief_kws"] == ["狐狸 妹妹"]

    def test_brief_keywords_take_priority(self, monkeypatch):
        """⚠️ brief 有词 ⇒ 优先用它（不回落）。"""
        captured = {}

        def _fake_submit(request, *, crawl_fn=None):
            captured["keywords"] = list(request.keywords or [])
            return {"run_id": "r1"}

        monkeypatch.setattr(
            "app.services.research.run_executor.submit_crawl_run", _fake_submit
        )

        sess = _session("new_crawl", note_ids=[])
        sess["research_brief"] = {
            "status": "ready",
            "material_mode": "new_crawl",
            "search_keywords": ["初始词"],
        }
        sess["intent_pack"] = {"targeted_keywords": ["定向词"]}

        asyncio.run(svc._start_crawl(sess))

        assert captured["keywords"] == ["初始词"]

    def test_no_keywords_anywhere_fails_clearly(self, monkeypatch):
        """⚠️ 两处都没词 ⇒ 明确报错（不猜词）。"""
        sess = _session("new_crawl", note_ids=[])
        sess["research_brief"] = {"status": "ready", "material_mode": "new_crawl"}
        sess["intent_pack"] = {}

        run_id, err = asyncio.run(svc._start_crawl(sess))

        assert run_id is None
        assert err and "targeted_keywords" in err


# ── 7. 批次 2 语义不被破坏 ─────────────────────────────────────────────


class TestBatch2SemanticsPreserved:
    def test_same_task_retry_still_idempotent(self, env):
        """⚠️ 批次 2：同一任务重试 ⇒ 幂等返回，**不**采集。"""
        sess = _session("reuse", note_ids=["n1"])
        sess["research_topics"] = {"summary": "原结果", "findings": []}
        sess["research_topics_task_id"] = "task_1"
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", task_id="task_1"))

        assert env["calls"]["crawl"] == 0
        assert env["calls"]["synth"] == 0
        assert out["status"] == "done"
        assert out["research_topics"]["summary"] == "原结果"

    def test_reuse_mode_never_crawls(self, env):
        """⚠️ 批次 2：`reuse` ⇒ 0 次采集。"""
        sess = _session("reuse", note_ids=["n1"])
        env["install"](sess)

        asyncio.run(svc.run_research("s1", task_id="task_1"))

        assert env["calls"]["crawl"] == 0

    def test_unauthorized_still_blocks(self, env):
        """⚠️ 批次 2：未授权 ⇒ 不采集、不综合。"""
        sess = _session("new_crawl", note_ids=["n1"])
        sess["research_authorization"] = _auth(granted=False)
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", task_id="task_1"))

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "not_authorized"

    def test_reauthorization_new_crawl_still_crawls_once(self, env):
        """⚠️ 批次 2 修正：重新授权 + `new_crawl` ⇒ 仍新采集一次。"""
        sess = _session("new_crawl", note_ids=["n1"])
        sess["research_brief"]["search_keywords"] = ["关键词"]
        sess["research_authorization"] = _auth(task_id="task_1", run_id="run_old")
        sess["research_task_id"] = "task_2"
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", task_id="task_2"))

        assert env["calls"]["crawl"] == 1
        assert out["status"] == "done", f"status={out['status']} err={out.get('error')}"


# ── 8. 确认校验（纯函数）───────────────────────────────────────────────


class TestConfirmationValidation:
    def test_valid_confirmation_passes(self):
        sess = {
            "research_supplement": {
                "status": "pending",
                "keywords": ["a"],
                "result_version": "V1",
                "task_id": "t1",
            },
            "research_topics_result_version": "V1",
        }
        ok, reason = sup_mod.validate_supplement_confirmation(
            sess, confirmed_result_version="V1", task_id="t1"
        )
        assert ok is True
        assert reason == ""

    def test_no_pending(self):
        ok, reason = sup_mod.validate_supplement_confirmation({})
        assert ok is False
        assert reason == "no_pending_supplement"

    def test_round_limit(self):
        sess = {
            "research_supplement": {
                "status": "pending",
                "keywords": ["a"],
                "result_version": "V1",
                "task_id": "t1",
            },
            "research_topics_result_version": "V1",
            "research_supplement_rounds": 1,
        }
        ok, reason = sup_mod.validate_supplement_confirmation(
            sess, confirmed_result_version="V1", task_id="t1"
        )
        assert ok is False
        assert reason == "supplement_round_limit"

    def test_version_mismatch(self):
        sess = {
            "research_supplement": {
                "status": "pending",
                "keywords": ["a"],
                "result_version": "V1",
                "task_id": "t1",
            },
            "research_topics_result_version": "V2",
        }
        ok, reason = sup_mod.validate_supplement_confirmation(
            sess, confirmed_result_version="V1", task_id="t1"
        )
        assert ok is False
        assert reason == "supplement_version_mismatch"

    def test_task_mismatch(self):
        sess = {
            "research_supplement": {
                "status": "pending",
                "keywords": ["a"],
                "result_version": "V1",
                "task_id": "t1",
            },
            "research_topics_result_version": "V1",
        }
        ok, reason = sup_mod.validate_supplement_confirmation(
            sess, confirmed_result_version="V1", task_id="t2"
        )
        assert ok is False
        assert reason == "supplement_task_mismatch"

    def test_no_keywords(self):
        sess = {
            "research_supplement": {
                "status": "pending",
                "keywords": [],
                "result_version": "V1",
                "task_id": "t1",
            },
            "research_topics_result_version": "V1",
        }
        ok, reason = sup_mod.validate_supplement_confirmation(
            sess, confirmed_result_version="V1", task_id="t1"
        )
        assert ok is False
        assert reason == "supplement_no_keywords"


# ── 9. 待确认建议的生成 ────────────────────────────────────────────────


class TestProposalGeneration:
    def test_proposal_records_version_and_keywords(self, env, monkeypatch):
        """⚠️ 证据不足 ⇒ 产生待确认建议（关联结果版本）。"""
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        env["install"](sess)

        # 综合器返回空发现 ⇒ 证据不足
        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )

        out = asyncio.run(svc.run_research("s1", task_id="task_1"))

        assert out["status"] == "done"
        assert env["calls"]["crawl"] == 0, "产生建议时不得采集"
        sup = sess.get("research_supplement")
        assert sup is not None
        assert sup["status"] == "pending"
        assert sup["keywords"] == ["狐狸 妹妹", "狐狸 女教师"]
        assert sup["result_version"] == sess["research_topics_result_version"]

    def test_no_proposal_without_keywords(self, env, monkeypatch):
        """⚠️ 没有定向关键词 ⇒ **不产生建议**（不猜词）。"""
        sess = _session("reuse_then_supplement", note_ids=["n1"])
        sess["intent_pack"] = {"targeted_keywords": []}
        env["install"](sess)

        monkeypatch.setattr(
            "app.services.research.research_synthesis.synthesize_findings",
            lambda *a, **k: ([], {"llm_called": True, "parse_error": None}, ""),
        )

        asyncio.run(svc.run_research("s1", task_id="task_1"))

        assert not sess.get("research_supplement")


# ── 10. session_store：结果版本变化 ⇒ 旧建议失效（M6 / P1）─────────────


class TestSessionStoreInvalidation:
    def test_result_version_change_marks_proposal_stale(self, tmp_path, monkeypatch):
        """⚠️ 结果版本变化 ⇒ 待确认建议变为 `stale`（V3e）。"""
        from app.services.research import session_store

        sid = "a" * 32  # ⚠️ session_id 必须匹配 `_ID_RE`（16~64 位十六进制）
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        (sessions_dir / f"{sid}.json").write_text(
            '{"research_session_id": "' + sid + '",'
            ' "research_supplement": {"status": "pending", "keywords": ["a"],'
            ' "result_version": "V1"},'
            ' "research_topics_result_version": "V1"}',
            encoding="utf-8",
        )

        monkeypatch.setattr(session_store, "SESSIONS_DIR", sessions_dir)
        session_store.patch_session(
            sid, {"research_topics_result_version": "V2"}
        )

        rec = session_store.load_session(sid)
        assert rec["research_supplement"]["status"] == "stale"
        assert rec["research_supplement"]["stale_reason"] == "result_version_changed"


# ── 11. Session 契约：补采字段必须能被前端读到 ─────────────────────────


class TestSessionRecordExposesSupplement:
    """⚠️ `research_supplement` 必须出现在 `ResearchSessionRecord` 里。

    缺陷背景：批次 3 首版把建议存进了 session，但**没**加到
    `ResearchSessionRecord` ⇒ Pydantic 校验时把它**丢掉**
    ⇒ 前端 `session.research_supplement` 恒为 `undefined`
    ⇒ 「建议是否 stale」「是否还能补采」的判定全部失效。
    """

    def test_research_supplement_survives_model_validation(self):
        from app.models.schemas import ResearchSessionRecord

        rec = ResearchSessionRecord.model_validate(
            {
                "research_session_id": "s1",
                "research_supplement": {
                    "status": "pending",
                    "keywords": ["狐狸 妹妹"],
                    "result_version": "V1",
                },
                "research_supplement_rounds": 1,
            }
        )
        dumped = rec.model_dump()
        assert dumped["research_supplement"]["status"] == "pending"
        assert dumped["research_supplement"]["keywords"] == ["狐狸 妹妹"]
        assert dumped["research_supplement_rounds"] == 1

    def test_old_session_without_supplement_defaults(self):
        """⚠️ 旧 session 没有这两个字段 ⇒ 缺省可用（向后兼容）。"""
        from app.models.schemas import ResearchSessionRecord

        rec = ResearchSessionRecord.model_validate({"research_session_id": "s1"})
        assert rec.research_supplement is None
        assert rec.research_supplement_rounds == 0

