# -*- coding: utf-8 -*-
"""S8 批次 4：三个出口（结束研究 / 继续研究 / 进入创作）+ trace `crawl`/`gate`。

## 覆盖的验收场景（对应批次 4 指令 §七）

### 出口①「结束研究」
| 场景 | 期望 |
|---|---|
| 结束研究 | `research_closed_at` **正确保存** |
| 刷新 / 重新打开 | 结束记录**仍能读取** |
| 独立成果视图 | 显示 Findings 与证据（读**已持久化**结果，**不重跑研究**） |
| 结束研究 | **不触发 Writer**、不创建写稿任务 |

### 出口③「进入创作」
| 场景 | 期望 |
|---|---|
| 仅确认 Findings | **不触发** Writer |
| 历史创作承诺 | **不触发**当前任务写稿 |
| 当前任务有效承诺 | **能够通过** |
| Writer 收到 `research_findings_block` | 交接机制**不被破坏** |
| 旧材料选择 / 版本冲突保护 | **不被破坏** |

### Trace
| 场景 | 期望 |
|---|---|
| `new_crawl` | trace 有**真实** `crawl`、`gate` 记录 |
| `reuse` | **不伪造**这两个执行记录 |
| 两者 | trace 能**区分**真实执行路径 |

## 原则

- **不发真实 LLM 请求**（全部 stub）
- **不跑真实采集**（`_start_crawl` / `crawl_fn` 注入 stub）
- **不打真实网络**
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

from app.services.research import creation_commit as cc_mod  # noqa: E402
from app.services.research import research_topics_service as svc  # noqa: E402
from app.services.research import session_store as session_store_mod  # noqa: E402


# ══════════════════════════════════════════════════════════════════════
# 出口①：research_closed_at 持久化
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture
def store_env(tmp_path, monkeypatch):
    """把 session_store 指向临时目录（**不**碰真实数据）。"""
    monkeypatch.setattr(session_store_mod, "SESSIONS_DIR", tmp_path / "research_sessions")
    return tmp_path


def test_research_closed_at_is_persisted_and_readable(store_env):
    """结束研究后 `research_closed_at` 正确保存，且能重新读取。"""
    rec = session_store_mod.create_session(user_goal_raw="测试主题")
    sid = rec["research_session_id"]

    # 初始：未结束
    assert session_store_mod.load_session(sid).get("research_closed_at") in (None, "")

    # 用户明确「结束研究」
    closed_at = "2026-11-28T10:00:00+00:00"
    session_store_mod.patch_session(sid, {"research_closed_at": closed_at})

    # ⚠️ **重新打开会话**（重新从磁盘读）⇒ 结束记录仍存在
    reread = session_store_mod.load_session(sid)
    assert reread.get("research_closed_at") == closed_at

    # ⚠️ 重新打开继续研究 ⇒ 标记被清除
    session_store_mod.patch_session(sid, {"research_closed_at": None})
    assert session_store_mod.load_session(sid).get("research_closed_at") in (None, "")


def test_research_closed_at_does_not_touch_research_state(store_env):
    """⚠️ 结束研究**不改变**研究结果 / Findings / 材料（决策 1 硬要求）。"""
    rec = session_store_mod.create_session(user_goal_raw="测试主题")
    sid = rec["research_session_id"]
    session_store_mod.patch_session(
        sid,
        {
            "research_topics": {"findings": [{"finding_id": "f1"}], "summary": "s"},
            "material_refs": {"note_ids": ["n1"], "run_id": "r1", "run_ids": ["r1"], "notes": []},
            "stage": "materials_ready",
        },
    )
    before = session_store_mod.load_session(sid)

    session_store_mod.patch_session(sid, {"research_closed_at": "2026-11-28T10:00:00+00:00"})
    after = session_store_mod.load_session(sid)

    assert after["research_topics"] == before["research_topics"]
    assert after["material_refs"] == before["material_refs"]
    assert after["stage"] == before["stage"]


def test_research_closed_at_is_optional_in_schema():
    """`research_closed_at` **不新增 stage**，只是可选字段。"""
    from app.models.schemas import ResearchSessionRecord

    rec = ResearchSessionRecord.model_validate(
        {"research_session_id": "s1", "research_closed_at": "2026-11-28T10:00:00+00:00"}
    )
    assert rec.research_closed_at == "2026-11-28T10:00:00+00:00"

    rec2 = ResearchSessionRecord.model_validate({"research_session_id": "s1"})
    assert rec2.research_closed_at is None
    # ⚠️ stage 集合**未被扩展**
    assert "research_closed" not in str(ResearchSessionRecord.model_fields["stage"].annotation)


def test_patch_request_accepts_and_clears_research_closed_at():
    """PATCH 请求体支持设置与清除 `research_closed_at`。"""
    from app.models.schemas import ResearchSessionPatchRequest

    req = ResearchSessionPatchRequest(research_closed_at="2026-11-28T10:00:00+00:00")
    assert req.research_closed_at == "2026-11-28T10:00:00+00:00"
    dumped = req.model_dump(exclude_unset=True)
    assert "research_closed_at" in dumped

    # ⚠️ 显式传 `null` ⇒ 也要出现在 dump 里（否则清不掉）
    req2 = ResearchSessionPatchRequest(research_closed_at=None)
    assert "research_closed_at" in req2.model_dump(exclude_unset=True)


# ══════════════════════════════════════════════════════════════════════
# 出口③：当前任务校验
# ══════════════════════════════════════════════════════════════════════


def _session_with_commit(task_id: str, commit_task_id: str, **extra):
    """构造一个「有创作承诺」的 session。"""
    return {
        "research_task_id": task_id,
        "research_authorization": {"granted": True, "task_id": task_id},
        "research_brief": {"creation_goal": "写一篇对比评测"},
        "intent_pack": {
            "confirmed_title": "旧标题",
            "confirmed_angle": "旧角度",
            "creation_commit_task_id": commit_task_id,
        },
        **extra,
    }


def test_current_task_commitment_is_valid():
    """当前任务的有效创作承诺能够通过。"""
    sess = _session_with_commit("T1", "T1")
    ok, reason = cc_mod.resolve_creation_commit(sess)
    assert ok is True
    assert reason == "ok"


def test_stale_commitment_is_rejected():
    """⚠️ **旧** `confirmed_title` 不能自动证明本次已决定创作。"""
    # T2 = 重新授权后的当前任务；承诺绑定的是 T1
    sess = _session_with_commit("T2", "T1")
    ok, reason = cc_mod.resolve_creation_commit(sess)
    assert ok is False
    assert reason == "stale_commitment"


def test_unbound_commitment_is_rejected():
    """有任务身份但承诺**未绑定** ⇒ 无法证明归属 ⇒ 保守拒绝。"""
    sess = {
        "research_task_id": "T1",
        "research_authorization": {"granted": True, "task_id": "T1"},
        "research_brief": {"creation_goal": "写一篇对比评测"},
        "intent_pack": {"confirmed_title": "旧标题"},
    }
    ok, reason = cc_mod.resolve_creation_commit(sess)
    assert ok is False
    assert reason == "unknown_task"


def test_brief_creation_goal_alone_is_current_task_commitment():
    """⚠️ 只有 Brief 的创作目标（用户一开始就说明创作意图）⇒ **天然**属于当前任务。

    ⚠️ Brief 随每次研究请求**整体替换** ⇒ 不存在跨任务残留问题。
    """
    sess = {
        "research_task_id": "T2",
        "research_authorization": {"granted": True, "task_id": "T2"},
        "research_brief": {"creation_goal": "写一篇对比评测"},
        "intent_pack": {},
    }
    ok, reason = cc_mod.resolve_creation_commit(sess)
    assert ok is True
    assert reason == "ok"


def test_session_without_task_identity_keeps_legacy_behavior():
    """⚠️ S8 批次 2 之前的**老会话**（没有任务身份）⇒ 不堵死它的写稿路径。

    ⚠️ 老会话**不存在**「跨任务残留」这回事 —— 它压根没有「任务」维度。
    ⚠️ 但一旦它**有了**任务身份，旧承诺就会正确被判为 `stale_commitment`。
    """
    sess = {
        "research_brief": {"subject": "某主题"},
        "intent_pack": {"confirmed_title": "旧标题"},
    }
    ok, reason = cc_mod.resolve_creation_commit(sess)
    assert ok is True
    assert reason == "ok"

    # ⚠️ 同一份承诺 + 新任务身份 ⇒ 立刻变成「旧承诺残留」
    sess2 = dict(sess)
    sess2["research_task_id"] = "T2"
    sess2["research_authorization"] = {"granted": True, "task_id": "T2"}
    ok2, reason2 = cc_mod.resolve_creation_commit(sess2)
    assert ok2 is False
    assert reason2 == "unknown_task"


def test_findings_only_does_not_count_as_commitment():
    """⚠️ 仅确认 Findings **不**构成创作承诺。"""
    sess = {
        "research_task_id": "T1",
        "research_authorization": {"granted": True, "task_id": "T1"},
        "research_brief": {"subject": "某主题"},
        "intent_pack": {},
        "research_findings_selection": {
            "selections": [{"finding_id": "f1", "status": "accepted"}]
        },
    }
    ok, reason = cc_mod.resolve_creation_commit(sess)
    assert ok is False
    assert reason == "no_commitment"


def test_selected_opportunity_alone_is_rejected_when_stale():
    """⚠️ 旧 `selected_opportunity` 不能单独触发写稿。"""
    sess = {
        "research_task_id": "T2",
        "research_authorization": {"granted": True, "task_id": "T2"},
        "research_brief": {"subject": "某主题"},
        "intent_pack": {},
        "selected_opportunity": {"index": 0, "title": "旧方向"},
    }
    ok, reason = cc_mod.resolve_creation_commit(sess)
    assert ok is False
    assert reason == "unknown_task"

def test_bind_creation_commit_does_not_overwrite_existing():
    """⚠️ 已绑定的归属**不覆盖** —— 否则旧承诺会被新任务「洗白」。"""
    pack = {"confirmed_title": "x", "creation_commit_task_id": "T1"}
    out = cc_mod.bind_creation_commit_task(pack, task_id="T2")
    assert out["creation_commit_task_id"] == "T1"


def test_bind_creation_commit_fresh_reconfirmation_rebinds():
    """⚠️ 用户在**新任务**里重新确认方向 ⇒ 必须能重新绑定到当前任务。

    ⚠️ 否则「一律不覆盖」会让用户**永远进不去 Writer**。
    """
    pack = {"confirmed_title": "新方向", "creation_commit_task_id": "T1"}
    out = cc_mod.bind_creation_commit_task(pack, task_id="T2", fresh=True)
    assert out["creation_commit_task_id"] == "T2"


def test_pack_commit_changed_detects_reconfirmation():
    """⚠️ 路由用的「本轮是否重新确认了方向」判定。"""
    from app.api.routes_research_session import _pack_commit_changed

    old = {"confirmed_title": "旧", "confirmed_angle": "旧角度"}
    assert _pack_commit_changed(old, {"confirmed_title": "新", "confirmed_angle": "旧角度"}) is True
    assert _pack_commit_changed(old, {"confirmed_title": "旧", "confirmed_angle": "新角度"}) is True
    # ⚠️ 承诺没变 ⇒ 不是「重新确认」
    assert _pack_commit_changed(old, dict(old)) is False
    # ⚠️ 旧 pack 为空 + 新 pack 有承诺 ⇒ 算「本轮新确认」
    assert _pack_commit_changed(None, {"confirmed_title": "新"}) is True


def test_bind_creation_commit_with_empty_task_writes_nothing():
    """任务身份取不到 ⇒ **不写**绑定（无法证明归属）。"""
    pack = {"confirmed_title": "x"}
    out = cc_mod.bind_creation_commit_task(pack, task_id="")
    assert "creation_commit_task_id" not in out


def test_handoff_rejects_stale_commitment(tmp_path, monkeypatch):
    """⚠️ **后端权威**：旧创作承诺不得创建 handoff。"""
    from app.services.research import handoff_store

    # ⚠️ 写盘目录指向临时目录（**不**碰真实 handoff 数据）
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", tmp_path / "creation_handoffs")
    monkeypatch.setattr(handoff_store, "load_session", lambda sid: _handoff_session("T2", "T1"))

    with pytest.raises(ValueError) as exc:
        handoff_store.create_handoff_from_session("s1")
    assert "no_current_creation_commitment" in str(exc.value)
    # ⚠️ **不得**留下半成品 handoff
    assert not (tmp_path / "creation_handoffs").exists() or not list(
        (tmp_path / "creation_handoffs").glob("*.json")
    )


def test_handoff_accepts_legacy_session_without_task_identity(tmp_path, monkeypatch):
    """⚠️ **老会话**（S8 批次 2 之前、没有任务身份）⇒ 写稿路径**不得被堵死**。

    ⚠️ 老会话没有「任务」维度 ⇒ 不存在「跨任务残留」⇒ 不该被 `unknown_task` 拦下。
    """
    from app.services.research import handoff_store

    sess = {
        "research_brief": {"subject": "某主题", "creation_goal": "写一篇对比评测"},
        "intent_pack": {"confirmed_title": "旧标题"},
        "material_refs": {"note_ids": ["n1"], "run_id": "r1", "run_ids": ["r1"], "notes": []},
    }
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", tmp_path / "creation_handoffs")
    monkeypatch.setattr(handoff_store, "load_session", lambda sid: sess)

    # ⚠️ 会走到「材料加载」阶段 ⇒ 这里只验证**没有**被创作承诺拦下
    try:
        handoff_store.create_handoff_from_session("s1")
    except ValueError as exc:
        assert "creation_commitment" not in str(exc.value), (
            "老会话不得被创作承诺校验拦下"
        )


def test_handoff_rejects_findings_only(tmp_path, monkeypatch):
    """⚠️ **后端权威**：仅确认 Findings 不得创建 handoff。"""
    from app.services.research import handoff_store

    sess = {
        "research_brief": {"subject": "某主题"},
        "research_task_id": "T1",
        "research_authorization": {"granted": True, "task_id": "T1"},
        "intent_pack": {},
        "research_findings_selection": {
            "selections": [{"finding_id": "f1", "status": "accepted"}]
        },
        "material_refs": {"note_ids": ["n1"], "run_id": "r1", "run_ids": ["r1"], "notes": []},
    }
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", tmp_path / "creation_handoffs")
    monkeypatch.setattr(handoff_store, "load_session", lambda sid: sess)

    with pytest.raises(ValueError) as exc:
        handoff_store.create_handoff_from_session("s1")
    assert "no_creation_commitment" in str(exc.value)


def _handoff_session(current_task: str, commit_task: str) -> Dict[str, Any]:
    """一个「有材料、有 brief、但创作承诺已过期」的 session。"""
    return {
        "research_brief": {"subject": "某主题", "creation_goal": "写一篇对比评测"},
        "research_task_id": current_task,
        "research_authorization": {"granted": True, "task_id": current_task},
        "intent_pack": {
            "confirmed_title": "旧标题",
            "confirmed_angle": "旧角度",
            "creation_commit_task_id": commit_task,
        },
        "material_refs": {"note_ids": ["n1"], "run_id": "r1", "run_ids": ["r1"], "notes": []},
    }


def test_research_findings_snapshot_mechanics_unchanged():
    """⚠️ 研究发现快照机制**不被破坏**（出口③ 保留既有交接机制）。"""
    from app.services.research.handoff_store import build_research_findings_snapshot
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )

    sess = {
        "research_brief": {"status": "ready", "subject": "主题", "search_keywords": ["k"]},
        "material_refs": {"note_ids": ["n1"], "run_id": "r1", "run_ids": ["r1"], "notes": []},
        "research_topics": {
            "findings": [
                {
                    "finding_id": "f1",
                    "title": "T",
                    "finding": "结论",
                    "why": "w",
                    "limitations": "l",
                    "evidence_strength": "strong",
                    "kind": "observation",
                    "supporting_evidence": [{"note_id": "n1", "kind": "comment", "excerpt": "e"}],
                    "counter_evidence": [],
                }
            ],
        },
        "research_topics_result_version": "V1",
    }
    # ⚠️ 指纹必须与「当前输入」一致 ⇒ fresh（否则选择会被判 stale）
    fp = compute_current_input_fingerprint(sess)
    sess["research_topics_input_fingerprint"] = fp
    sess["research_findings_selection"] = {
        "result_version": "V1",
        "input_fingerprint": fp,
        "selections": [{"finding_id": "f1", "status": "accepted"}],
    }

    snap = build_research_findings_snapshot(sess)
    assert snap is not None
    assert snap.get("result_version") == "V1"
    assert len(snap.get("findings") or []) == 1


# ══════════════════════════════════════════════════════════════════════
# Trace：`crawl` / `gate`
# ══════════════════════════════════════════════════════════════════════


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


def _auth(task_id="T1", run_id="", run_owner=None):
    return {
        "granted": True,
        "task_id": task_id,
        "authorized_run_id": run_id,
        "authorized_run_task_id": (task_id if run_id else "") if run_owner is None else run_owner,
        "material_mode": "",
        "source": "test",
    }


@pytest.fixture
def trace_env(monkeypatch):
    """安装 stub 环境（无 LLM、无真实采集）。"""
    from app.services.research import session_store as real_session_store

    calls = {"crawl": 0, "synth": 0}
    calls["crawl_kwargs"] = []

    def _install(record: Dict[str, Any]):
        stub = _StubSessionStore(record)
        monkeypatch.setattr(real_session_store, "load_session", stub.load_session)
        monkeypatch.setattr(real_session_store, "patch_session", stub.patch_session)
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
            detail_out["keywords"] = ["kw"]
        return "run_new", None

    async def _fake_await(run_id, *, timeout_sec=0.0):
        return "done", {"run_id": run_id, "status": "done"}

    async def _fake_sync(session_id, run_id):
        return []

    def _fake_synth(*a, **k):
        calls["synth"] += 1
        return [], {"llm_called": True, "parse_error": None}, ""

    # ⚠️ 材料必须**非空**才能进入综合（空材料 ⇒ status=empty）。
    #    用真实 `bundle_to_work` 构造（与 S4 / 批次 2 测试一致）。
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
    return {"calls": calls, "install": _install, "monkeypatch": monkeypatch}


def _session(mode: str, note_ids=None, **extra):
    sess = {
        "research_session_id": "s1",
        "user_goal_raw": "u",
        "research_brief": {
            "status": "ready",
            "subject": "主题",
            "search_keywords": ["k"],
        },
        "stage": "materials_ready",
        "material_refs": {
            "note_ids": list(note_ids or []),
            "run_id": "r1",
            "run_ids": ["r1"],
            "notes": [],
        },
        "research_authorization": _auth(),
        "research_task_id": "T1",
        "run_ids": ["r1"],
        "messages": [],
        # ⚠️ **S8 批次 4.5 · M2-g**：这些 trace 用例测的是**第二轮**
        #    （定向研究）的执行路径 ⇒ 必须有已确认方向，
        #    否则会被 M2-g 的守卫判成「第一轮 ⇒ 不综合」。
        "intent_pack": {"confirmed_title": "角色动机分析"},
    }
    sess["research_brief"]["material_mode"] = mode
    sess.update(extra)
    return sess


def test_new_crawl_trace_has_real_crawl_and_gate(trace_env):
    """`new_crawl` 的 trace 必须含**真实** `crawl` 与 `gate` 记录。"""
    sess = _session("new_crawl", note_ids=["n1"])
    trace_env["install"](sess)

    out = asyncio.run(svc.run_research("s1", task_id="T1"))
    trace = out.get("agent_trace") or {}

    # ⚠️ `crawl` 段存在且反映**真实**执行
    assert "crawl" in trace, "new_crawl 的 trace 必须含 crawl 段"
    crawl = trace["crawl"]
    assert crawl["action"] == "started"
    assert crawl["run_id"] == "run_new"
    assert crawl["status"] == "done"
    assert crawl["reused"] is False
    assert crawl["keyword_source"] == "research_brief"
    assert crawl["keywords"] == ["kw"]

    # ⚠️ `gate` 段存在且是**真实**门禁结果
    assert "gate" in trace, "new_crawl 的 trace 必须含 gate 段"
    gate = trace["gate"]
    assert gate["passed"] is True
    assert gate["stage"] == "retrieval_allowed"


def test_reuse_trace_does_not_fake_crawl_or_gate(trace_env):
    """⚠️ `reuse` **不得**伪造 `crawl` / `gate` 执行记录。"""
    sess = _session("reuse", note_ids=["n1"])
    trace_env["install"](sess)

    out = asyncio.run(svc.run_research("s1", task_id="T1"))
    trace = out.get("agent_trace") or {}

    assert "crawl" not in trace, "reuse 不得含 crawl 执行记录"
    assert "gate" not in trace, "reuse 不得含 gate 执行记录"
    # ⚠️ 确实**没采集**
    assert trace_env["calls"]["crawl"] == 0


def test_trace_distinguishes_real_execution_paths(trace_env):
    """⚠️ 两种模式**必须**能通过 trace 区分。"""
    traces = {}
    for mode in ("new_crawl", "reuse"):
        sess = _session(mode, note_ids=["n1"])
        trace_env["install"](sess)
        out = asyncio.run(svc.run_research("s1", task_id="T1"))
        traces[mode] = out.get("agent_trace") or {}

    assert "crawl" in traces["new_crawl"]
    assert "crawl" not in traces["reuse"]
    assert traces["new_crawl"]["crawl"]["action"] == "started"


def test_needs_clarification_trace_records_gate_block(trace_env):
    """门禁拦下时，trace 的 `gate` 段如实记录**未通过**。"""
    sess = _session("new_crawl", note_ids=[])
    sess["research_brief"]["status"] = "needs_clarification"
    sess["research_brief"]["clarifying_question"] = "你想研究什么？"
    trace_env["install"](sess)

    out = asyncio.run(svc.run_research("s1", task_id="T1"))
    trace = out.get("agent_trace") or {}

    assert trace.get("gate", {}).get("passed") is False
    assert trace.get("gate", {}).get("stage") == "needs_clarification"
    # ⚠️ 门禁拦下 ⇒ **没有采集**
    assert trace_env["calls"]["crawl"] == 0
    assert "crawl" not in trace


# ══════════════════════════════════════════════════════════════════════
# 出口②：继续研究（研究状态块 + Prompt 覆盖度）
# ══════════════════════════════════════════════════════════════════════


def test_research_state_block_exposes_evidence_gaps():
    """⚠️ 出口②第 2 条：Agent 必须能看到**证据缺口**。"""
    from app.services.research.research_state_block import build_research_state_block

    sess = {
        "research_topics": {
            "summary": "总体",
            "findings": [
                {
                    "finding_id": "f1",
                    "title": "T",
                    "finding": "结论",
                    "why": "w",
                    "limitations": "只覆盖了官方口径",
                    "evidence_strength": "medium",
                    "kind": "observation",
                    "supporting_evidence": [{"note_id": "n1"}],
                    "counter_evidence": [],
                }
            ],
            "limitations": ["样本量偏小"],
            "scope": {"notes_used": 3},
        },
        "research_topics_input_fingerprint": "FP1",
    }
    block = build_research_state_block(sess)
    assert "当前**证据缺口**" in block
    assert "只覆盖了官方口径" in block
    assert "样本量偏小" in block


def test_research_state_block_no_result_still_declares_gap():
    """⚠️ 没有研究结果时也要如实说「还没有结论」。"""
    from app.services.research.research_state_block import build_research_state_block

    block = build_research_state_block({})
    assert "尚未产生研究发现" in block
    assert "没有形成研究结论" in block


def test_material_chat_prompt_covers_exit2_invariants():
    """⚠️ 出口②：Prompt 必须覆盖 §7.3 的五项约定（关键项）。"""
    from pathlib import Path

    prompt = Path("app/prompts/material_chat_prompt.txt").read_text(encoding="utf-8")

    # ① 结合已有 Findings / 材料回答
    assert "当前研究状态" in prompt
    assert "追问更深的问题" in prompt
    # ② 如实说明证据不足和未覆盖内容
    assert "证据缺口" in prompt or "还缺什么" in prompt
    # ③ 补采要解释必要性 / 预期价值 / 具体方向
    assert "为什么**需要补" in prompt
    assert "预期**能补上什么" in prompt
    assert "具体**准备往哪个方向深入" in prompt
    # ④ 用户拒绝后继续回答
    assert "拒绝/暂不" in prompt
    assert "不要**再劝" in prompt
    # ⑤ 不要求用户自行整理材料 / 设计检索词
    assert "也不得让用户去写检索词" in prompt
    assert "不要让用户自己写检索词" in prompt
    # ⚠️ 不能被改成「每轮机械提补采」
    assert "不要每轮机械地提补采" in prompt


def test_material_chat_digest_prompt_uses_research_state():
    """⚠️ 整理阶段也必须能看到研究状态（否则 holds 会漏 Findings）。"""
    from pathlib import Path

    digest = Path("app/prompts/material_chat_digest_prompt.txt").read_text(encoding="utf-8")
    assert "{research_state}" in digest
    assert "已确认的研究发现" in digest
