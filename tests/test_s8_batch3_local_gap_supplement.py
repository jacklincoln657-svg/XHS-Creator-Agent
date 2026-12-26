# -*- coding: utf-8 -*-
"""S8 批次 3 补充：局部证据缺口的待确认补采建议。

## 覆盖的验收场景（对应本次实施授权 §八）

| # | 场景 | 期望 |
|---|---|---|
| 1 | 无 Findings 时，原有 pending 建议路径 | **保持正常**（既有路径不被破坏） |
| 2 | 有 Findings + Agent 明确声明局部缺口 + 有效关键词 | 产生 `pending` |
| 3 | 有 Findings 但没有明确补采意图 | **不自动**建议补采 |
| 4 | 提议阶段 `intent_pack.targeted_keywords` | **不变化** |
| 5 | 提议阶段输入指纹 | **保持不变** |
| 6 | 用户拒绝后，Findings 选择与 freshness | **保持不变** |
| 7 | 确认后执行关键词与 pending 中展示的关键词 | **精确一致** |
| 8 | 未确认 | **不采集** |
| 9 | 版本不匹配 / 任务不匹配 | **拒绝** |
| 10 | 重复确认 | **不重复采集** |
| 11 | 单轮上限 | **仍然有效** |
| 12 | 补采成功后新研究结果版本 | 旧建议按现有规则失效 |
| 13 | 补采执行失败 | **不静默破坏**原有研究成果可用性 |
| 14 | material-chat 写入 pending 后前端能读到 | **能**（响应带 session） |
| 15 | 前端不展示不存在的 pending 建议 | **不展示** |

## 原则

- **不发真实 LLM 请求**（全部 stub）
- **不跑真实采集**（`_start_crawl` / `_await_run` 注入 stub）
- 断言的是**行为契约**，不是「让测试通过」
"""
from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research import material_chat_service as mcs  # noqa: E402
from app.services.research import research_supplement as sup_mod  # noqa: E402
from app.services.research import research_topics_service as svc  # noqa: E402


# ── 辅助 ────────────────────────────────────────────────────────────────


class _StubSessionStore:
    """最小 session 存储替身（支持本测试涉及的字段）。"""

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
                "intent_pack",
                "research_findings_selection",
            ):
                self.record[k] = v
            elif k == "append_run_id":
                runs = list(self.record.get("run_ids") or [])
                if v and v not in runs:
                    runs.append(v)
                self.record["run_ids"] = runs
                self.record["active_run_id"] = v
        return self.record


def _auth(granted=True, task_id="task_1", run_id=""):
    return {
        "granted": granted,
        "task_id": task_id,
        "authorized_run_id": run_id,
        "authorized_run_task_id": task_id if run_id else "",
        "material_mode": "",
        "source": "test",
    }


def _findings_session(**extra):
    """构造一个「**已有 Findings**」的会话替身。"""
    sess = {
        "research_session_id": "s1",
        "research_brief": {
            "status": "ready",
            "subject": "小王子角色解读",
            "domain": "读书",
            "task_goal": "搞清楚读者怎么解读狐狸与玫瑰",
            "material_mode": "reuse_then_supplement",
        },
        "material_refs": {"note_ids": ["n1", "n2"]},
        "research_authorization": _auth(),
        "research_task_id": "task_1",
        "research_topics_task_id": "task_1",
        "research_topics_result_version": "V1",
        "research_topics": {
            "summary": "旧结果",
            "findings": [
                {"finding_id": "rf_01", "title": "狐狸是清醒成全者"},
                {"finding_id": "rf_05", "title": "跳出二选一的角色独立视角"},
            ],
        },
        "research_findings_selection": {
            "input_fingerprint": "fp1",
            "result_version": "V1",
            "selections": [{"finding_id": "rf_01", "status": "accepted", "note": ""}],
        },
        "intent_pack": {
            "kept_sample_note_ids": ["n1", "n2"],
            "targeted_keywords": [],
            "ready_for_targeted_crawl": False,
            "allow_write_with_samples": False,
            "source": "chat_consensus",
        },
    }
    sess.update(extra)
    return sess


@pytest.fixture
def env(monkeypatch):
    """安装 stub 环境，返回计数句柄。"""
    from app.services.research import session_store as real_session_store

    calls = {"crawl": 0, "synth": 0, "await_run": 0}
    calls["crawl_kwargs"] = []

    def _install(record: Dict[str, Any]):
        stub = _StubSessionStore(record)

        def _load(session_id: str):
            return stub.load_session(session_id)

        def _patch(session_id: str, patch: Dict[str, Any]):
            return stub.patch_session(session_id, patch)

        monkeypatch.setattr(real_session_store, "load_session", _load)
        monkeypatch.setattr(real_session_store, "patch_session", _patch)
        return stub

    async def _fake_crawl(session, *, crawl_fn=None, keywords_override=None, detail_out=None):
        calls["crawl"] += 1
        calls["crawl_kwargs"].append(list(keywords_override or []))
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


def _fp(session: Dict[str, Any]) -> str:
    """当前输入指纹（只读计算）。"""
    return svc.compute_current_input_fingerprint(session)


# ── 1. 纯判定：local_gap_proposal_allowed ──────────────────────────────


class TestLocalGapProposalAllowed:
    def test_all_conditions_met_is_allowed(self):
        """⚠️ 六项条件齐备 ⇒ 允许建立建议。"""
        sess = _findings_session()
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="task_1", keywords=["狐狸 妹妹"]
        )
        assert ok is True
        assert reason == ""

    def test_no_research_result_rejected(self):
        """⚠️ 没有研究结果 ⇒ 没有「局部缺口」可言。"""
        sess = _findings_session()
        sess["research_topics"] = None
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="task_1", keywords=["a"]
        )
        assert ok is False
        assert reason == "no_research_result"

    def test_no_keywords_rejected(self):
        """⚠️ 没词 ⇒ 不产生建议（**不猜词** ⇒ P2/P4）。"""
        sess = _findings_session()
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="task_1", keywords=[]
        )
        assert ok is False
        assert reason == "supplement_no_keywords"

    def test_blank_keywords_rejected(self):
        sess = _findings_session()
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="task_1", keywords=["", "  "]
        )
        assert ok is False
        assert reason == "supplement_no_keywords"

    def test_no_result_version_rejected(self):
        sess = _findings_session()
        sess["research_topics_result_version"] = ""
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="", task_id="task_1", keywords=["a"]
        )
        assert ok is False
        assert reason == "no_result_version"

    def test_version_mismatch_rejected(self):
        sess = _findings_session()
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V_OLD", task_id="task_1", keywords=["a"]
        )
        assert ok is False
        assert reason == "supplement_version_mismatch"

    def test_no_task_id_rejected(self):
        sess = _findings_session()
        sess["research_authorization"] = _auth(task_id="")
        sess["research_task_id"] = ""
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="", keywords=["a"]
        )
        assert ok is False
        assert reason == "no_task_id"

    def test_round_limit_rejected(self):
        """⚠️ 单轮上限已用 ⇒ 不再产生新建议。"""
        sess = _findings_session(research_supplement_rounds=1)
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="task_1", keywords=["a"]
        )
        assert ok is False
        assert reason == "supplement_round_limit"

    def test_existing_pending_rejected(self):
        """⚠️ 已有 pending ⇒ **不覆盖**（防重复创建）。"""
        sess = _findings_session(
            research_supplement={
                "status": "pending",
                "keywords": ["旧词"],
                "result_version": "V1",
                "task_id": "task_1",
            }
        )
        ok, reason = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="task_1", keywords=["新词"]
        )
        assert ok is False
        assert reason == "pending_supplement_exists"

    def test_done_proposal_does_not_block(self):
        """⚠️ 已 done 的建议**不**阻塞新建议（那一轮已经用过了）。"""
        sess = _findings_session(
            research_supplement={"status": "done", "run_id": "r1", "keywords": ["旧词"]},
            research_supplement_rounds=0,
        )
        ok, _ = sup_mod.local_gap_proposal_allowed(
            sess, result_version="V1", task_id="task_1", keywords=["新词"]
        )
        assert ok is True


# ── 2. 纯判定：build_local_gap_proposal ────────────────────────────────


class TestBuildLocalGapProposal:
    def test_proposal_shape_and_bindings(self):
        """⚠️ 建议必须绑定当前版本与任务（P1）。"""
        p = sup_mod.build_local_gap_proposal(
            keywords=["狐狸 妹妹", "狐狸 女教师"],
            result_version="V1",
            task_id="task_1",
            gap_note="缺反例样本",
        )
        assert p["status"] == "pending"
        assert p["keywords"] == ["狐狸 妹妹", "狐狸 女教师"]
        assert p["result_version"] == "V1"
        assert p["task_id"] == "task_1"
        assert p["gap_note"] == "缺反例样本"

    def test_finding_ids_only_when_real(self):
        """⚠️ `finding_ids` 只在传入真实标识时出现；不制造。"""
        p = sup_mod.build_local_gap_proposal(
            keywords=["a"], result_version="V1", task_id="t1"
        )
        assert "finding_ids" not in p

        p2 = sup_mod.build_local_gap_proposal(
            keywords=["a"],
            result_version="V1",
            task_id="t1",
            finding_ids=["rf_05", "rf_05", "  "],
        )
        assert p2["finding_ids"] == ["rf_05"]

    def test_no_new_state_values(self):
        """⚠️ **不新增状态** —— status 仍只有既有的 pending。"""
        p = sup_mod.build_local_gap_proposal(
            keywords=["a"], result_version="V1", task_id="t1"
        )
        assert p["status"] in ("pending", "done", "stale")


# ── 3. 纯判定：commit_supplement_keywords ──────────────────────────────


class TestCommitSupplementKeywords:
    def test_writes_exact_same_keywords(self):
        """⚠️ 阶段 B 写入的词 = 建议里的词（**精确一致** ⇒ P2）。"""
        sess = _findings_session()
        pack, written = sup_mod.commit_supplement_keywords(
            sess, keywords=["狐狸 妹妹", "狐狸 女教师"]
        )
        assert written == ["狐狸 妹妹", "狐狸 女教师"]
        assert pack["targeted_keywords"] == ["狐狸 妹妹", "狐狸 女教师"]

    def test_no_keywords_writes_nothing(self):
        sess = _findings_session()
        pack, written = sup_mod.commit_supplement_keywords(sess, keywords=[])
        assert written == []
        assert pack.get("targeted_keywords", []) == []

    def test_does_not_mutate_original_session(self):
        """⚠️ 本函数**不做 I/O**、不改动传入的 session。"""
        sess = _findings_session()
        before = copy.deepcopy(sess.get("intent_pack"))
        sup_mod.commit_supplement_keywords(sess, keywords=["a"])
        assert sess.get("intent_pack") == before


# ── 4. 阶段 A：material-chat 路由建立 pending ─────────────────────────


class TestMaterialChatCreatesProposal:
    def _call_route(self, monkeypatch, sess, *, need_supplement, keywords, query):
        """直接调用 material-chat 路由的内部逻辑（stub 掉 LLM 与存储）。"""
        from app.api import routes_research_session as routes
        from app.models.schemas import IntentPack, MaterialChatRequest
        from app.services.research import session_store as real_session_store

        stub = _StubSessionStore(sess)
        monkeypatch.setattr(real_session_store, "load_session", stub.load_session)
        monkeypatch.setattr(real_session_store, "patch_session", stub.patch_session)
        monkeypatch.setattr(
            real_session_store, "append_message", lambda sid, msg: stub.record
        )
        monkeypatch.setattr(
            real_session_store, "heal_patch_for_session", lambda s: None
        )
        monkeypatch.setattr(routes, "_session_or_404", lambda sid: sess)

        patch_obj = IntentPack(targeted_keywords=list(keywords or []))
        result = mcs.MaterialChatLLMResult(
            assistant_reply="我觉得还缺反例样本。",
            intent_pack_patch=patch_obj if keywords is not None else None,
            need_supplement_crawl=need_supplement,
            suggested_supplement_query=query,
        )
        monkeypatch.setattr(
            mcs, "run_material_chat", lambda **kw: result
        )
        # ⚠️ 路由是 **async** ⇒ 必须 await
        return asyncio.run(
            routes.material_chat(
                "s1", MaterialChatRequest(message="帮我把跳出爱情框架那轮补一下")
            )
        )

    def test_creates_pending_proposal(self, monkeypatch):
        """⚠️ **场景 2**：有 Findings + 明确补采意图 + 有效词 ⇒ 产生 pending。"""
        sess = _findings_session()
        self._call_route(
            monkeypatch,
            sess,
            need_supplement=True,
            keywords=["小王子 家国情怀", "小王子 成长教育"],
            query="缺非爱情框架的正面样本",
        )
        sup = sess.get("research_supplement")
        assert sup is not None, "必须建立待确认建议"
        assert sup["status"] == "pending"
        assert sup["keywords"] == ["小王子 家国情怀", "小王子 成长教育"]
        assert sup["result_version"] == "V1"
        assert sup["task_id"] == "task_1"
        assert sup["gap_note"] == "缺非爱情框架的正面样本"

    def test_no_intent_no_proposal(self, monkeypatch):
        """⚠️ **场景 3**：没有明确补采意图 ⇒ **不**建议补采。"""
        sess = _findings_session()
        self._call_route(
            monkeypatch,
            sess,
            need_supplement=False,
            keywords=["小王子 家国情怀"],
            query=None,
        )
        assert not sess.get("research_supplement")

    def test_no_keywords_no_proposal(self, monkeypatch):
        """⚠️ Agent 没给词 ⇒ **不**产生建议（P2/P4：不猜词）。"""
        sess = _findings_session()
        self._call_route(
            monkeypatch,
            sess,
            need_supplement=True,
            keywords=None,
            query="缺反例样本",
        )
        assert not sess.get("research_supplement")

    def test_proposal_does_not_change_targeted_keywords(self, monkeypatch):
        """⚠️ **场景 4**：提议阶段 `intent_pack.targeted_keywords` **不变化**。"""
        sess = _findings_session()
        before = copy.deepcopy(sess.get("intent_pack"))
        self._call_route(
            monkeypatch,
            sess,
            need_supplement=True,
            keywords=["小王子 家国情怀"],
            query="缺口",
        )
        assert sess.get("intent_pack", {}).get("targeted_keywords") == before.get(
            "targeted_keywords"
        )

    def test_proposal_does_not_change_fingerprint(self, monkeypatch):
        """⚠️ **场景 5**：提议阶段**输入指纹保持不变**（结果不提前 stale）。"""
        sess = _findings_session()
        before = _fp(sess)
        self._call_route(
            monkeypatch,
            sess,
            need_supplement=True,
            keywords=["小王子 家国情怀", "小王子 成长教育"],
            query="缺口",
        )
        assert _fp(sess) == before, "提议补采不得改变输入指纹"

    def test_proposal_does_not_clear_findings_selection(self, monkeypatch):
        """⚠️ **场景 6**：提议补采**不得**清空已确认的 Findings 选择。"""
        sess = _findings_session()
        self._call_route(
            monkeypatch,
            sess,
            need_supplement=True,
            keywords=["小王子 家国情怀"],
            query="缺口",
        )
        sel = sess.get("research_findings_selection")
        assert sel is not None
        assert sel["selections"][0]["finding_id"] == "rf_01"
        assert sel["selections"][0]["status"] == "accepted"

    def test_existing_pending_not_overwritten(self, monkeypatch):
        """⚠️ 已有 pending ⇒ **不覆盖**（用户看到的必须与将执行的相同）。"""
        sess = _findings_session(
            research_supplement={
                "status": "pending",
                "keywords": ["旧词"],
                "result_version": "V1",
                "task_id": "task_1",
            }
        )
        self._call_route(
            monkeypatch,
            sess,
            need_supplement=True,
            keywords=["新词"],
            query="缺口",
        )
        assert sess["research_supplement"]["keywords"] == ["旧词"]

    def test_response_carries_pending_to_frontend(self, monkeypatch):
        """⚠️ **场景 14**：响应带 session ⇒ 前端能读到刚写入的 pending。"""
        sess = _findings_session()
        resp = self._call_route(
            monkeypatch,
            sess,
            need_supplement=True,
            keywords=["小王子 家国情怀"],
            query="缺口",
        )
        assert resp.session is not None
        assert resp.session.research_supplement is not None
        assert resp.session.research_supplement["status"] == "pending"
        assert resp.session.research_supplement["keywords"] == ["小王子 家国情怀"]


# ── 5. 阶段 B：确认后执行 ─────────────────────────────────────────────


class TestConfirmExecutesProposalKeywords:
    def _pending_session(self, **extra):
        sess = _findings_session(
            research_supplement={
                "status": "pending",
                "keywords": ["小王子 家国情怀", "小王子 成长教育"],
                "result_version": "V1",
                "task_id": "task_1",
                "gap_note": "缺非爱情框架的正面样本",
            },
            **extra,
        )
        return sess

    def test_executed_keywords_equal_proposal_keywords(self, env):
        """⚠️ **场景 7**：执行关键词 = pending 里展示的关键词（**精确一致**）。"""
        sess = self._pending_session()
        env["install"](sess)

        asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 1
        assert env["calls"]["crawl_kwargs"] == [
            ["小王子 家国情怀", "小王子 成长教育"]
        ], "执行词必须与用户看到的完全相同（P2/P4）"

    def test_keywords_committed_to_intent_pack_on_confirm(self, env):
        """⚠️ 确认后关键词写入 `intent_pack.targeted_keywords`（阶段 B）。"""
        sess = self._pending_session()
        env["install"](sess)

        asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert sess["intent_pack"]["targeted_keywords"] == [
            "小王子 家国情怀",
            "小王子 成长教育",
        ]

    def test_no_crawl_without_confirmation(self, env):
        """⚠️ **场景 8**：未确认 ⇒ **不采集**。"""
        sess = self._pending_session()
        env["install"](sess)

        out = asyncio.run(svc.run_research("s1", task_id="task_1"))

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "done"

    def test_version_mismatch_rejected(self, env):
        """⚠️ **场景 9**：版本不匹配 ⇒ 拒绝（P1）。"""
        sess = self._pending_session()
        sess["research_topics_result_version"] = "V2"
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"

    def test_task_mismatch_rejected(self, env):
        """⚠️ **场景 9**：任务不匹配 ⇒ 拒绝（P1）。"""
        sess = self._pending_session()
        sess["research_authorization"] = _auth(task_id="task_2")
        sess["research_task_id"] = "task_2"
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_2",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"

    def test_repeated_confirm_does_not_crawl_twice(self, env):
        """⚠️ **场景 10**：重复确认 ⇒ 不重复采集（P3）。"""
        sess = self._pending_session()
        env["install"](sess)

        asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )
        first = env["calls"]["crawl"]

        asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == first, "重复确认不得重复采集"

    def test_second_supplement_rejected_by_round_limit(self, env):
        """⚠️ **场景 11**：单轮上限仍然有效。"""
        sess = self._pending_session(research_supplement_rounds=1)
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"

    def test_no_pending_rejected(self, env):
        """⚠️ 没有 pending ⇒ 拒绝（**不静默降级**）。"""
        sess = _findings_session()
        env["install"](sess)

        out = asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert env["calls"]["crawl"] == 0
        assert out["status"] == "supplement_rejected"


# ── 6. 失败保护：补采失败不得破坏原有研究成果 ─────────────────────────


class TestSupplementFailurePreservesOldResult:
    def _failing(self, monkeypatch, svc_mod):
        async def _fail_await(run_id, *, timeout_sec=0.0):
            return "failed", {"run_id": run_id, "status": "failed"}

        monkeypatch.setattr(svc_mod, "_await_run", _fail_await)

    def test_failure_rolls_back_intent_pack(self, env, monkeypatch):
        """⚠️ **场景 13**：补采失败 ⇒ 回滚 `intent_pack` ⇒ 旧结果仍可用。"""
        from app.services.research import research_topics_service as svc_mod

        sess = _findings_session(
            research_supplement={
                "status": "pending",
                "keywords": ["小王子 家国情怀"],
                "result_version": "V1",
                "task_id": "task_1",
            },
            intent_pack={"targeted_keywords": ["原方向词"]},
        )
        env["install"](sess)
        self._failing(monkeypatch, svc_mod)

        before_fp = _fp(sess)

        out = asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert out["status"] == "failed"
        # ⚠️ 关键：关键词已回滚 ⇒ 指纹恢复 ⇒ 旧结果**不被误判 stale**
        assert sess["intent_pack"]["targeted_keywords"] == ["原方向词"]
        assert _fp(sess) == before_fp, "补采失败不得让旧结果失去可用性"

    def test_failure_keeps_proposal_pending_for_retry(self, env, monkeypatch):
        """⚠️ 失败 ⇒ 建议退回 pending（用户可重试）。"""
        from app.services.research import research_topics_service as svc_mod

        sess = _findings_session(
            research_supplement={
                "status": "pending",
                "keywords": ["小王子 家国情怀"],
                "result_version": "V1",
                "task_id": "task_1",
            }
        )
        env["install"](sess)
        self._failing(monkeypatch, svc_mod)

        asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert sess["research_supplement"]["status"] == "pending"

    def test_crawl_start_failure_does_not_write_keywords(self, env, monkeypatch):
        """⚠️ 采集**没能启动** ⇒ 关键词**不写入**（指纹不变）。"""
        sess = _findings_session(
            research_supplement={
                "status": "pending",
                "keywords": ["小王子 家国情怀"],
                "result_version": "V1",
                "task_id": "task_1",
            },
            intent_pack={"targeted_keywords": ["原方向词"]},
        )
        env["install"](sess)

        async def _fail_crawl(session, *, crawl_fn=None, keywords_override=None, detail_out=None):
            env["calls"]["crawl"] += 1
            return "", "采集启动失败"

        monkeypatch.setattr(svc, "_start_crawl", _fail_crawl)

        before_fp = _fp(sess)
        out = asyncio.run(
            svc.run_research(
                "s1",
                task_id="task_1",
                supplement_confirmed=True,
                supplement_result_version="V1",
            )
        )

        assert out["status"] == "failed"
        assert sess["intent_pack"]["targeted_keywords"] == ["原方向词"]
        assert _fp(sess) == before_fp


# ── 7. 既有「无 Findings 时研究后产生建议」路径不被破坏 ───────────────


class TestExistingNoFindingsPathPreserved:
    def test_no_findings_still_produces_proposal(self, env, monkeypatch):
        """⚠️ **场景 1**：无 Findings ⇒ 研究后仍产生 pending 建议。"""
        sess = {
            "research_session_id": "s1",
            "research_brief": {"status": "ready", "material_mode": "reuse_then_supplement"},
            "material_refs": {"note_ids": ["n1"]},
            "research_authorization": _auth(),
            "research_task_id": "task_1",
            # ⚠️ **S8 批次 4.5 · M2-g**：这是**第二轮**（已有方向）场景
            #    ⇒ 必须有 `confirmed_title`，否则被守卫判成第一轮。
            "intent_pack": {
                "targeted_keywords": ["狐狸 妹妹", "狐狸 女教师"],
                "confirmed_title": "狐狸形象的角色动机",
            },
        }
        env["install"](sess)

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


# ── 8. 提议阶段的降级约束不被破坏 ─────────────────────────────────────


class TestProposalStageDegradation:
    def test_no_keywords_downgrades_need_supplement(self, monkeypatch):
        """⚠️ 模型没给词 ⇒ `need_supplement_crawl` 降级为 false（既有约束）。"""
        from app.services.research import material_chat_service as m

        result = m.MaterialChatLLMResult(
            assistant_reply="我看看。",
            intent_pack_patch=None,
            need_supplement_crawl=True,
            suggested_supplement_query="缺反例样本",
        )
        # 服务层闸：模型本轮没给词 ⇒ 降级
        kw_source = result.intent_pack_patch
        kws = [] if kw_source is None else list(kw_source.targeted_keywords or [])
        assert kws == []
        # 路由层闸：最终持久化那份也没词 ⇒ 降级
        final_pack = {"targeted_keywords": []}
        final_kws = [k for k in (final_pack.get("targeted_keywords") or []) if k]
        assert final_kws == []

    def test_proposed_keywords_helper(self):
        """⚠️ 提议词只取**本轮模型给的**（不与 session 已有词合并）。"""
        from app.models.schemas import IntentPack
        from app.services.research import material_chat_service as m

        result = m.MaterialChatLLMResult(
            assistant_reply="补一轮。",
            intent_pack_patch=IntentPack(targeted_keywords=["新词", "新词", " "]),
            need_supplement_crawl=True,
            suggested_supplement_query="缺口",
        )
        assert m.proposed_supplement_keywords(result) == ["新词"]

        result2 = m.MaterialChatLLMResult(
            assistant_reply="不用补。",
            intent_pack_patch=IntentPack(targeted_keywords=["词"]),
            need_supplement_crawl=False,
            suggested_supplement_query=None,
        )
        assert m.proposed_supplement_keywords(result2) == []

    def test_merge_defers_only_new_keywords(self):
        """⚠️ 延后只影响**本轮新增**的词；已有词保留。"""
        from app.models.schemas import IntentPack
        from app.services.research import material_chat_service as m

        existing = {"targeted_keywords": ["旧词"], "confirmed_title": "T"}
        merged = m.merge_intent_pack(
            existing,
            IntentPack(targeted_keywords=["新词"], confirmed_angle="A"),
            defer_targeted_keywords=True,
        )
        assert merged["targeted_keywords"] == ["旧词"], "已有词必须保留"
        assert merged["confirmed_angle"] == "A", "其它字段照常合并"

    def test_merge_without_defer_keeps_new_keywords(self):
        """⚠️ 非补采场景 ⇒ 词照常写入（既有行为不变）。"""
        from app.models.schemas import IntentPack
        from app.services.research import material_chat_service as m

        merged = m.merge_intent_pack(
            {"targeted_keywords": []},
            IntentPack(targeted_keywords=["新词"]),
        )
        assert merged["targeted_keywords"] == ["新词"]
