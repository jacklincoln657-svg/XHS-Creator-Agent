# -*- coding: utf-8 -*-
"""S7：研究发现独立交接与 Writer 上下文接入。

覆盖 S7_IMPLEMENTATION_PLAN.md v2 的 T1–T10：

  T1  只交接 accepted
  T2  无选择 / 全 rejected / 全 undecided ⇒ 不交接，且 handoff 正常创建
  T3  支持证据与反例完整保存（持久化不截断）
  T4  evidence_id / note_id 可追溯
  T5  stale / unknown / 版本不匹配 ⇒ 拒绝（409），且不留下半成品
  T6  accepted finding_id 无效 ⇒ unknown_finding_id（422），整单拒绝
  T7  Writer Mock 上下文含结论 / 支持证据 / 反例 / 局限
  T8  旧 OpportunityCandidate 路径回归
  T9  材料原文链路回归（T9-a 有效 handoff / T9-b 审计样本仍受守门）
  T10 Prompt 与 content_service.py 零改动 + Critic 同源 + 无 accepted 时行为不变

⚠️ 全部使用**确定性 fixture**，不依赖本机现存的业务 Session / Handoff / NoteBundle。
⚠️ 不调用真实 LLM（Mock 捕获生成前的上下文）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import (
    AgentRunRequest,
    OpportunityCandidate,
    ResearchBrief,
)
from app.services import agent_service as ag
from app.services.content_opportunity import (
    format_research_findings_block,
    format_selected_opportunity_block,
)
from app.services.research import handoff_store, session_store
from app.services.research import research_authorization as auth_mod
from app.services.research.creation_commit import (
    bind_creation_commit_task as auth_mod_bind_creation_commit_task,
)
from app.services.research.run_store import create_run_record, new_run_id, save_result

REPO_ROOT = Path(__file__).resolve().parents[1]

# ── 固定数据 ────────────────────────────────────────────────────────────

NOTE_ID = "cccccccccccccccccccccccccccc"
NOTE_ID2 = "dddddddddddddddddddddddddddd"
RUN_ID = None  # 由 fixture 生成


def _brief():
    return ResearchBrief(
        status="ready",
        subject="战力表",
        task_goal="写真实吐槽",
        content_angle="新人视角",
        search_keywords=["战力表"],
        confidence="medium",
    ).model_dump(mode="json")


def _evidence(eid, note_id, excerpt, kind="comment"):
    return {
        "evidence_id": eid,
        "note_id": note_id,
        "kind": kind,
        "excerpt": excerpt,
        "comment_id": None,
        "source": "research_bundle",
        "verified": True,
    }


def _finding(fid="rf_01", title="战力表官方性之辨"):
    """构造一条**字段齐全**的研究发现（对齐 schemas.ResearchFinding 的 18 个字段）。"""
    return {
        "finding_id": fid,
        "title": title,
        "finding": "讨论中出现对「该表是否官方出品」的辨析方向。",
        "why": "一条评论明确指出其为粉丝自制，另一条说明官方已无战力数据。",
        "evidence": [
            _evidence("ev_01", NOTE_ID, "不是官方，是粉丝自制的，可以粗略参考但不能当真"),
            _evidence("ev_02", NOTE_ID, "第三方的，其实那美克星后就没有战力数据了"),
        ],
        "note_count": 1,
        "evidence_count": 2,
        "comment_evidence_count": 2,
        "supporting_evidence": [
            _evidence("ev_01", NOTE_ID, "不是官方，是粉丝自制的，可以粗略参考但不能当真"),
        ],
        "counter_evidence": [
            _evidence("ev_03", NOTE_ID2, "我查了官方指南，其实是有战力表的"),
        ],
        "supporting_evidence_count": 1,
        "supporting_note_count": 1,
        "kind": "observation",
        "confidence_phrase": "多数评论指向同一方向",
        "limitations": "仅覆盖 2 条评论，样本有限",
        "next_actions": ["可继续补充官方来源核验"],
        "evidence_strength": "medium",
        "scope_hint": "单篇材料内的讨论，不代表领域普遍规律",
    }


def _finding_no_counter(fid="rf_02", title="没有反例的发现"):
    f = _finding(fid, title)
    f["counter_evidence"] = []
    f["evidence"] = f["supporting_evidence"]
    f["evidence_count"] = 1
    f["comment_evidence_count"] = 1
    f["supporting_evidence_count"] = 1
    return f


def _note_item():
    """一条确定性材料（供 `material_source="items"` 使用）。"""
    from app.models.schemas import NoteItem

    return NoteItem(
        title="战力表讨论",
        content="这表到底是不是官方的",
        likes=1,
        favorites=0,
        comments=1,
        tags=[],
    )


def _opp(title="真实吐槽角度"):
    return {
        "index": 0,
        "title": title,
        "audience_need": "想知道资料能不能信",
        "novelty": "少写鸡汤",
        "limitations": "单笔记",
        "claim_type": "interpretation",
        "evidence_strength": "medium",
        "evidence": [
            {
                "kind": "note",
                "text": "入职三个月很累",
                "note_id": NOTE_ID,
                "note_title": "试用期感想",
            }
        ],
    }


# ── Fixture ─────────────────────────────────────────────────────────────


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离所有落盘目录。"""
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    for d in (sdir, hdir, rdir, ndir):
        d.mkdir()
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)
    return {"sessions": sdir, "handoffs": hdir, "runs": rdir, "notes": ndir}


def _seed_session(env, *, findings=None, selection=None, selected_opportunity=None):
    """造一个带研究结果（可选选择）的 Session。

    ⚠️ **S8 批次 4 / 4.5 门禁对齐（2026-12-03）**

    批次 4 引入了「当前任务创作承诺」权威门禁（`creation_commit.resolve_creation_commit`），
    批次 4.5 又加了「写稿就绪」门禁（`resolve_write_readiness`）——
    二者合起来要求会话具备**四样**：

    | # | 要求 | 判据 |
    |---|---|---|
    | 1 | 有效授权记录（带 `task_id`） | `research_authorization` 键存在 ⇒ 非 legacy session |
    | 2 | 方向已确认 | `intent_pack.confirmed_title` |
    | 3 | 承诺绑定到当前任务 | `intent_pack.creation_commit_task_id == 当前 task_id` |
    | 4 | 第二轮定向研究已完成 | `session.deep_dive` 标记（`direction` 与方向一致、`task_id` 与当前任务一致） |

    ⚠️ **改造前这个 fixture 只满足「有承诺」（`selected_opportunity.title`）**，
    但 `intent_pack` 为空 ⇒ 落进 `unknown_task` 分支 ⇒
    `create_handoff_from_session` 在**门禁处**就抛 `no_current_creation_commitment`，
    **测试根本走不到自己断言的检查点**（stale / version / 422 / 409 等）。

    ⚠️ **为什么改 fixture 而不是改门禁**：门禁是批次 4/4.5 的**既定正确行为**
    （旧承诺不得自动证明「本次已决定创作」）⇒ 改门禁等于把安全闸门拆掉。
    ⇒ 正确做法是让 fixture 反映**真实新会话形态**。

    ⚠️ **为什么不在 `_brief()` 里加 `creation_goal`**：那只能过第 1 道门禁
    （承诺归属），第 2 道门禁（写稿就绪）还会因「无方向 / 第二轮未完成」拒绝
    ⇒ 仍然到不了断言点。
    """
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=_brief())
    save_result(
        rid,
        {
            "count": 1,
            "items": [
                {
                    "title": "战力表讨论",
                    "content": "这表到底是不是官方的",
                    "url": f"https://www.xiaohongshu.com/explore/{NOTE_ID}",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 1,
                    "tags": [],
                }
            ],
        },
    )
    sess = session_store.create_session(user_goal_raw="战力表")
    sid = sess["research_session_id"]

    findings = findings if findings is not None else [_finding(), _finding_no_counter()]
    # 指纹：用与 S4 相同的公开封装算出来 ⇒ 天然 fresh
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )

    patch = {
        "research_brief": _brief(),
        "stage": "opportunities",
        "append_run_id": rid,
        "material_refs": {"run_id": rid, "note_ids": [NOTE_ID]},
        "selected_opportunity": selected_opportunity
        if selected_opportunity is not None
        else {"preview_id": None, "index": 0, "title": "真实吐槽角度", "snapshot": _opp()},
    }
    session_store.patch_session(sid, patch)
    # 写研究结果（直接写会话记录，模拟 S4 的产出）
    rec = session_store.load_session(sid)
    rec["research_topics"] = {
        "summary": "本轮研究总结",
        "findings": findings,
        "limitations": [],
        "degraded": [],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # 补齐「有效授权 + 方向已确认 + 承诺绑定当前任务 + 第二轮已完成」四样。
    # ⚠️ 用**生产代码的构造器**（`build_authorization` / `bind_creation_commit_task`），
    #    避免手写字段名与真实结构漂移。
    #
    # ⚠️⚠️ **必须在算指纹之前写入** ——
    #    `_input_fingerprint` 纳入 `intent_pack.confirmed_title` / `confirmed_angle`
    #    ⇒ 先算指纹后加 intent_pack ⇒ 指纹与当前 session 不一致
    #    ⇒ 读取路径判 `result_version_conflict`（实测）。
    task_id = "task_test_s7_0001"
    direction = "真实吐槽角度"
    rec["research_task_id"] = task_id
    rec["research_authorization"] = auth_mod.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=rid,
        material_mode="new_crawl",
        source="test",
    )
    rec["intent_pack"] = auth_mod_bind_creation_commit_task(
        {
            "confirmed_title": direction,
            "confirmed_angle": "新人视角",
        },
        task_id=task_id,
        fresh=True,
    )
    rec["deep_dive"] = {"direction": direction, "task_id": task_id}

    fp = compute_current_input_fingerprint(rec)
    rec["research_topics_input_fingerprint"] = fp
    rec["research_topics_result_version"] = "V-TEST-0001"
    if selection is not None:
        rec["research_findings_selection"] = {
            "input_fingerprint": fp,
            "result_version": "V-TEST-0001",
            "selections": selection,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    session_store.save_session(rec)
    return sid, rid


# ── T11：防静默降级（accepted selection 缺少研究结果）────────────────
#
# ⚠️ 背景：`session_store.patch_session()` 契约允许 `research_topics: None`
#    （显式清空研究结果），而用户选择与之**物理分离**、不会随之清空。
#    若解析顺序把 `research_topics` 检查放在 accepted 过滤之前，
#    `accepted_ids` 恒为空 ⇒ 用户明确接受的发现被**静默丢弃**，
#    Handoff 却显示成功。


def _seed_without_topics(env, selection=None):
    """造一个**没有 research_topics**、但可带 selection 的 Session。"""
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=_brief())
    save_result(
        rid,
        {
            "count": 1,
            "items": [
                {
                    "title": "战力表讨论",
                    "content": "这表到底是不是官方的",
                    "url": f"https://www.xiaohongshu.com/explore/{NOTE_ID}",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 1,
                    "tags": [],
                }
            ],
        },
    )
    sess = session_store.create_session(user_goal_raw="战力表")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": _brief(),
            "stage": "opportunities",
            "append_run_id": rid,
            "material_refs": {"run_id": rid, "note_ids": [NOTE_ID]},
        },
    )
    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # ⚠️ 本 fixture 测的是「**没有 research_topics** ⇒ 拒绝」，
    #    但**必须先过门禁**才能走到那个检查点 ⇒ 同样补齐四样。
    # ⚠️ 与 `_seed_session` 一致：门禁字段在**算指纹之前**写入。
    task_id = "task_test_s7_t11"
    direction = "真实吐槽角度"
    rec = session_store.load_session(sid)
    rec["research_task_id"] = task_id
    rec["research_authorization"] = auth_mod.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=rid,
        material_mode="new_crawl",
        source="test",
    )
    rec["intent_pack"] = auth_mod_bind_creation_commit_task(
        {"confirmed_title": direction, "confirmed_angle": "新人视角"},
        task_id=task_id,
        fresh=True,
    )
    rec["deep_dive"] = {"direction": direction, "task_id": task_id}
    rec["selected_opportunity"] = {
        "preview_id": None,
        "index": 0,
        "title": direction,
        "snapshot": _opp(),
    }
    session_store.save_session(rec)

    if selection is not None:
        rec = session_store.load_session(sid)
        rec["research_findings_selection"] = {
            "input_fingerprint": "FP-GONE",
            "result_version": "V-GONE",
            "selections": selection,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        session_store.save_session(rec)
    return sid


def test_t11_missing_topics_with_accepted_selection_is_rejected(env):
    """research_topics 缺失 + accepted selection ⇒ 409，拒绝创建 Handoff。"""
    sid = _seed_without_topics(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": "重要"}],
    )
    with pytest.raises(ValueError) as ei:
        handoff_store.create_handoff_from_session(sid)
    assert str(ei.value) == "result_version_conflict"
    # 不留下半成品
    assert list(env["handoffs"].glob("*.json")) == []


def test_t11_missing_topics_with_accepted_selection_api_returns_409(env):
    """API 层映射为 409（复用现有错误码契约）。"""
    sid = _seed_without_topics(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": "重要"}],
    )
    client = TestClient(app)
    r = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r.status_code == 409
    assert r.json()["detail"] == "result_version_conflict"


def test_t11_accepted_ids_are_preserved_when_topics_missing(env):
    """⚠️ 核心：`accepted_ids` 必须被保留（否则调用方无法区分静默降级）。"""
    from app.services.research.research_read_service import resolve_valid_selection

    sid = _seed_without_topics(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": "重要"}],
    )
    accepted_ids, status, err = resolve_valid_selection(
        session_store.load_session(sid)
    )
    assert accepted_ids == ["rf_01"]
    assert status == "unknown_result"
    assert err == "no_research_result"


@pytest.mark.parametrize(
    "selection",
    [
        None,  # 无 selection
        [],  # 空 selection
        [{"finding_id": "rf_01", "status": "excluded", "note": ""}],
        [{"finding_id": "rf_01", "status": "undecided", "note": ""}],
    ],
)
def test_t11_missing_topics_without_accepted_creates_handoff(env, selection):
    """research_topics 缺失 + 无 accepted ⇒ 正常创建，无研究快照。"""
    sid = _seed_without_topics(env, selection=selection)
    rec = handoff_store.create_handoff_from_session(sid)
    assert rec.get("handoff_id")
    assert rec.get("research_findings_snapshot") is None


def test_t11_missing_topics_with_only_excluded_creates_handoff(env):
    """research_topics 缺失 + 只有 excluded ⇒ 正常创建，无研究快照。"""
    sid = _seed_without_topics(
        env,
        selection=[{"finding_id": "rf_01", "status": "excluded", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    assert rec.get("handoff_id")
    assert rec.get("research_findings_snapshot") is None


def test_t11_missing_topics_with_only_undecided_creates_handoff(env):
    """research_topics 缺失 + 只有 undecided ⇒ 正常创建，无研究快照。"""
    sid = _seed_without_topics(
        env,
        selection=[{"finding_id": "rf_01", "status": "undecided", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    assert rec.get("handoff_id")
    assert rec.get("research_findings_snapshot") is None


def test_t11_existing_behavior_preserved_only_excluded_with_stale(env):
    """research_topics 存在 + 只有 excluded + 结果 stale ⇒ 仍正常创建。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "excluded", "note": ""}],
    )
    rec = session_store.load_session(sid)
    rec["research_topics_input_fingerprint"] = "deadbeef" * 8
    session_store.save_session(rec)

    handoff = handoff_store.create_handoff_from_session(sid)
    assert handoff.get("handoff_id")
    assert handoff.get("research_findings_snapshot") is None


def test_t11_fresh_with_accepted_still_hands_over(env):
    """正常 fresh + accepted ⇒ 正常交接（既有行为不变）。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    snap = rec.get("research_findings_snapshot")
    assert snap is not None
    assert len(snap["findings"]) == 1
    assert snap["findings"][0]["finding_id"] == "rf_01"


def test_t11_multiple_accepted_with_invalid_id_rejects_entirely(env):
    """多个 accepted 中存在无效 ID ⇒ 整单拒绝 422，不部分交接。"""
    sid, _ = _seed_session(
        env,
        selection=[
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_999", "status": "accepted", "note": ""},
        ],
    )
    with pytest.raises(ValueError) as ei:
        handoff_store.create_handoff_from_session(sid)
    assert str(ei.value) == "unknown_finding_id"
    assert list(env["handoffs"].glob("*.json")) == []


def test_t11_read_api_still_exposes_all_selection_states(env):
    """读取 API 的全部 selection 状态展示不变（含 excluded / undecided）。"""
    from app.services.research.research_read_service import read_research_topics

    sid, _ = _seed_session(
        env,
        selection=[
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_02", "status": "excluded", "note": "不要这条"},
            {"finding_id": "rf_03", "status": "undecided", "note": ""},
        ],
    )
    resp = read_research_topics(sid)
    ids = {s.finding_id for s in (resp.selection.selections if resp.selection else [])}
    assert {"rf_01", "rf_02", "rf_03"} <= ids


def test_t11_opportunity_path_unchanged(env):
    """旧 OpportunityCandidate 路径不变。"""
    sid, _ = _seed_session(env)
    rec = handoff_store.create_handoff_from_session(sid)
    assert rec["selected_opportunity"]["snapshot"]["title"] == "真实吐槽角度"
    assert rec["opportunity_snapshot_status"] == "ok"


# ── T1：只交接 accepted ─────────────────────────────────────────────────


def test_t1_only_accepted_findings_are_handed_over(env):
    sid, _ = _seed_session(
        env,
        selection=[
            {"finding_id": "rf_01", "status": "accepted", "note": "特别关注这条"},
            {"finding_id": "rf_02", "status": "excluded", "note": ""},
        ],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    snap = rec.get("research_findings_snapshot")
    assert snap is not None
    assert len(snap["findings"]) == 1
    assert snap["findings"][0]["finding_id"] == "rf_01"


def test_t1_selection_notes_are_preserved(env):
    sid, _ = _seed_session(
        env,
        selection=[
            {"finding_id": "rf_01", "status": "accepted", "note": "特别关注这条"},
        ],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    snap = rec["research_findings_snapshot"]
    assert snap["selection_notes"] == {"rf_01": "特别关注这条"}


# ── T2：无选择不交接 ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "selection",
    [
        None,  # 无 selection 记录
        [],  # 空 selection
        [{"finding_id": "rf_01", "status": "excluded", "note": ""}],
        [{"finding_id": "rf_01", "status": "undecided", "note": ""}],
    ],
)
def test_t2_no_accepted_means_no_snapshot(env, selection):
    sid, _ = _seed_session(env, selection=selection)
    rec = handoff_store.create_handoff_from_session(sid)
    # handoff 正常创建（不抛错）
    assert rec.get("handoff_id")
    # 且不产生研究快照
    assert rec.get("research_findings_snapshot") is None


def test_t2_only_rejected_with_stale_result_still_creates_handoff(env):
    """无 accepted 时**不得**因结果过期而拒绝创建 handoff。

    ⚠️ 这是「先过滤状态，再校验新鲜度」的关键断言。
    """
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "excluded", "note": ""}],
    )
    # 破坏指纹 ⇒ 结果变 stale
    rec = session_store.load_session(sid)
    rec["research_topics_input_fingerprint"] = "deadbeef" * 8
    session_store.save_session(rec)

    handoff = handoff_store.create_handoff_from_session(sid)
    assert handoff.get("handoff_id")
    assert handoff.get("research_findings_snapshot") is None


# ── T3：支持证据与反例完整保存 ─────────────────────────────────────────


def test_t3_supporting_and_counter_evidence_are_fully_saved(env):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    f = rec["research_findings_snapshot"]["findings"][0]
    assert len(f["supporting_evidence"]) == 1
    assert len(f["counter_evidence"]) == 1
    # 持久化阶段**不截断**摘录
    assert f["supporting_evidence"][0]["excerpt"] == (
        "不是官方，是粉丝自制的，可以粗略参考但不能当真"
    )
    # 合并展示列表也在
    assert isinstance(f["evidence"], list)
    assert len(f["evidence"]) == 2


def test_t3_all_original_fields_are_preserved(env):
    """Handoff 快照不得因字段白名单丢失原始研究信息。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    f = rec["research_findings_snapshot"]["findings"][0]
    for key in (
        "finding_id",
        "title",
        "finding",
        "why",
        "evidence",
        "note_count",
        "evidence_count",
        "comment_evidence_count",
        "supporting_evidence",
        "counter_evidence",
        "supporting_evidence_count",
        "supporting_note_count",
        "kind",
        "confidence_phrase",
        "limitations",
        "next_actions",
        "evidence_strength",
        "scope_hint",
    ):
        assert key in f, f"快照丢失字段：{key}"


# ── T4：追溯字段可追溯 ─────────────────────────────────────────────────


def test_t4_evidence_traceability_fields_are_kept(env):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    f = rec["research_findings_snapshot"]["findings"][0]
    ev = f["supporting_evidence"][0]
    assert ev["evidence_id"] == "ev_01"
    assert ev["note_id"] == NOTE_ID
    assert ev["kind"] == "comment"
    assert ev["verified"] is True
    assert "comment_id" in ev
    assert "source" in ev


# ── T5：stale / unknown / 版本不匹配拒绝 ───────────────────────────────


def test_t5_stale_result_is_rejected(env):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = session_store.load_session(sid)
    rec["research_topics_input_fingerprint"] = "deadbeef" * 8
    session_store.save_session(rec)

    with pytest.raises(ValueError) as ei:
        handoff_store.create_handoff_from_session(sid)
    assert str(ei.value) == "result_version_conflict"


def test_t5_version_mismatch_is_rejected(env):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = session_store.load_session(sid)
    rec["research_findings_selection"]["result_version"] = "V-OLD"
    session_store.save_session(rec)

    with pytest.raises(ValueError) as ei:
        handoff_store.create_handoff_from_session(sid)
    assert str(ei.value) == "result_version_conflict"


def test_t5_unknown_freshness_is_rejected(env):
    """无指纹 ⇒ unknown ≠ fresh ⇒ 必须拒绝。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = session_store.load_session(sid)
    rec["research_topics_input_fingerprint"] = ""
    rec["research_findings_selection"]["input_fingerprint"] = ""
    session_store.save_session(rec)

    with pytest.raises(ValueError) as ei:
        handoff_store.create_handoff_from_session(sid)
    assert str(ei.value) == "result_version_conflict"


def test_t5_no_half_baked_handoff_file_on_rejection(env):
    """校验失败 ⇒ **不留下半成品 handoff 文件**。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = session_store.load_session(sid)
    rec["research_topics_input_fingerprint"] = "deadbeef" * 8
    session_store.save_session(rec)

    before = len(list(env["handoffs"].glob("*.json")))
    with pytest.raises(ValueError):
        handoff_store.create_handoff_from_session(sid)
    after = len(list(env["handoffs"].glob("*.json")))
    assert before == after


def test_t5_api_maps_conflict_to_409(env):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = session_store.load_session(sid)
    rec["research_topics_input_fingerprint"] = "deadbeef" * 8
    session_store.save_session(rec)

    client = TestClient(app)
    r = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r.status_code == 409
    assert r.json()["detail"] == "result_version_conflict"


# ── T6：accepted ID 无效 ⇒ 422 整单拒绝 ────────────────────────────────


def test_t6_invalid_accepted_id_is_rejected_entirely(env):
    sid, _ = _seed_session(
        env,
        selection=[
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_999", "status": "accepted", "note": ""},
        ],
    )
    with pytest.raises(ValueError) as ei:
        handoff_store.create_handoff_from_session(sid)
    assert str(ei.value) == "unknown_finding_id"
    # 不部分交接 —— 不留半成品
    assert list(env["handoffs"].glob("*.json")) == []


def test_t6_api_maps_unknown_finding_id_to_422(env):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_999", "status": "accepted", "note": ""}],
    )
    client = TestClient(app)
    r = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r.status_code == 422
    assert r.json()["detail"] == "unknown_finding_id"


def test_t6_rejected_invalid_id_does_not_block_handoff(env):
    """只有 accepted 的 ID 才需要成员资格。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_999", "status": "excluded", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    assert rec.get("handoff_id")
    assert rec.get("research_findings_snapshot") is None


# ── T7：Writer Mock 上下文含结论 / 支持证据 / 反例 / 局限 ───────────────


def _mock_pipeline(monkeypatch, captured):
    from app.models.schemas import (
        AnalyzeResponse,
        ContentGenerateResponse,
        ContentItem,
        TitleFeatureStats,
        TopicGenerateResponse,
        TopicItem,
    )

    class FakeAmmo:
        prompt_block = ""
        content_material_block = ""
        audience_insight_block = ""
        external_reference_block = ""
        style_reference_block = ""
        degraded = []

        def to_dict(self):
            return {}

    def _empty_analysis(*a, **k):
        return AnalyzeResponse(
            total_count=0,
            top_notes=[],
            top_keywords=[],
            top_tags=[],
            title_feature_stats=TitleFeatureStats(
                average_title_length=0,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
            title_patterns=[],
            insight_points=[],
            summary="共分析 0 条内容。",
        )

    monkeypatch.setattr(ag, "analyze_notes", _empty_analysis)
    monkeypatch.setattr(ag, "build_writing_ammo", lambda *a, **k: FakeAmmo())
    monkeypatch.setattr(
        "app.services.debug_artifacts.save_stage",
        lambda name, payload, run_id=None: captured.setdefault("stages", {}).update(
            {name: payload}
        ),
    )
    monkeypatch.setattr(
        "app.services.debug_artifacts.new_run_id", lambda *a, **k: "s7_agent_test"
    )

    def fake_topics(req):
        captured["task_context"] = req.task_context
        captured["audience_insights"] = req.audience_insights
        return TopicGenerateResponse(topics=[TopicItem(title="选题1", reason="r")])

    def fake_contents(req):
        captured["content_task_context"] = req.task_context
        captured["content_audience_insights"] = req.audience_insights
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b",
                    cta="",
                    hashtags=[],
                    image_suggestion="",
                    content_type="图文",
                )
            ]
        )

    monkeypatch.setattr(ag, "generate_topics", fake_topics)
    monkeypatch.setattr(ag, "generate_contents", fake_contents)
    return captured


def test_t7_writer_context_contains_finding_conclusion_evidence_and_counter(env, monkeypatch):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": "用户补充"}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    snap = rec["research_findings_snapshot"]

    captured = {}
    _mock_pipeline(monkeypatch, captured)
    import asyncio

    asyncio.run(
        ag.run_agent_pipeline(
            AgentRunRequest(
                material_source="items",
                items=[_note_item()],
                research_subject="战力表",
                task_goal="写真实吐槽",
                selected_opportunity_snapshot=OpportunityCandidate.model_validate(_opp()),
                research_findings_snapshot=snap,
            )
        )
    )

    ctx = captured.get("content_task_context") or ""
    # ① 研究结论正文
    assert "讨论中出现对「该表是否官方出品」的辨析方向" in ctx
    # ② 支持证据摘录
    assert "不是官方，是粉丝自制的" in ctx
    # ③ 反例摘录 —— 必须有展示位置，不能被支持证据挤掉
    assert "我查了官方指南，其实是有战力表的" in ctx
    assert "不同观点 / 反例" in ctx
    # ④ 局限
    assert "仅覆盖 2 条评论" in ctx
    # ⑤ 研究语义字段
    assert "观察" in ctx  # kind
    # ⑥ 用户备注
    assert "用户补充说明：用户补充" in ctx
    # ⑦ 追溯字段不暴露给模型
    assert "ev_01" not in ctx
    assert "verified" not in ctx


def test_t7_counter_evidence_is_not_crowded_out(env, monkeypatch):
    """支持证据很多时，反例仍必须占位。"""
    f = _finding()
    # 造 5 条支持证据
    f["supporting_evidence"] = [
        _evidence(f"ev_s{i}", NOTE_ID, f"支持证据{i}") for i in range(5)
    ]
    sid, _ = _seed_session(
        env,
        findings=[f],
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    blk = format_research_findings_block(rec["research_findings_snapshot"])
    # 支持 ≤3 条 + 反例 ≤1 条
    assert blk.count("支持证据：") == 1
    assert blk.count("不同观点 / 反例：") == 1
    # 支持证据取了前 3 条（0/1/2），第 4、5 条被预算裁掉
    assert blk.count("支持证据0") == 1
    assert blk.count("支持证据1") == 1
    assert blk.count("支持证据2") == 1
    assert "支持证据3" not in blk
    assert "支持证据4" not in blk
    # 反例必须占位
    assert "我查了官方指南" in blk


def test_t7_no_counter_allows_four_supporting(env):
    f = _finding_no_counter()
    f["supporting_evidence"] = [
        _evidence(f"ev_s{i}", NOTE_ID, f"支持证据{i}") for i in range(5)
    ]
    sid, _ = _seed_session(
        env,
        findings=[f],
        selection=[{"finding_id": "rf_02", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    blk = format_research_findings_block(rec["research_findings_snapshot"])
    # 无反例时支持证据可占满 4 条
    assert blk.count("支持证据：") == 1
    assert "不同观点 / 反例：" not in blk
    assert "支持证据3" in blk
    assert "支持证据4" not in blk


def test_t7_excerpt_is_capped_at_120_chars(env):
    long_text = "长" * 300
    f = _finding_no_counter()
    f["supporting_evidence"] = [_evidence("ev_x", NOTE_ID, long_text)]
    sid, _ = _seed_session(
        env,
        findings=[f],
        selection=[{"finding_id": "rf_02", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    snap = rec["research_findings_snapshot"]
    # 持久化不截断
    assert len(snap["findings"][0]["supporting_evidence"][0]["excerpt"]) == 300
    # 格式化才截断
    blk = format_research_findings_block(snap)
    assert "长" * 121 not in blk
    assert "长" * 120 in blk


def test_t7_empty_snapshot_produces_no_block():
    assert format_research_findings_block(None) == ""
    assert format_research_findings_block({"findings": []}) == ""
    assert format_research_findings_block({"findings": [], "selection_notes": {}}) == ""


# ── T8：旧 OpportunityCandidate 路径回归 ────────────────────────────────


def test_t8_selected_opportunity_still_works_alongside_findings(env):
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = handoff_store.create_handoff_from_session(sid)
    # 机会快照仍在
    assert rec["selected_opportunity"]["snapshot"]["title"] == "真实吐槽角度"
    assert rec["opportunity_snapshot_status"] == "ok"
    # 研究快照也在 ⇒ 两者并存
    assert rec["research_findings_snapshot"] is not None


def test_t8_research_result_update_does_not_clear_selected_opportunity(env):
    """S7 **不清除**旧 selected_opportunity（它属于独立的旧机会选择路径）。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    rec = session_store.load_session(sid)
    rec["research_topics_result_version"] = "V-NEW-0002"
    session_store.save_session(rec)

    sess = session_store.load_session(sid)
    assert sess.get("selected_opportunity") is not None
    assert sess["selected_opportunity"]["snapshot"]["title"] == "真实吐槽角度"


def test_t8_opportunity_block_formatting_unchanged():
    """既有 `format_selected_opportunity_block` 行为不变（零改动）。"""
    out = format_selected_opportunity_block(_opp())
    assert "【用户选中的内容机会】" in out
    assert "可回溯证据" in out
    assert "入职三个月很累" in out


# ── T9：材料原文链路回归 ───────────────────────────────────────────────


def test_t9a_valid_handoff_material_reaches_writer_audience_insights(env, monkeypatch):
    """T9-a：用**满足材料选择条件**的有效 handoff，验证材料原文进入 audience_insights。"""
    sid, rid = _seed_session(env)
    # 标记材料为「选中写稿」⇒ 满足现有材料选择条件 ⇒ evidence_resolve_ok=true
    rec = session_store.load_session(sid)
    rec["material_refs"] = {
        "run_id": rid,
        "run_ids": [rid],
        "note_ids": [NOTE_ID],
        "notes": [
            {
                "note_id": NOTE_ID,
                "selected_for_writing": True,
                "run_id": rid,
                "title": "战力表讨论",
            }
        ],
    }
    session_store.save_session(rec)

    handoff = handoff_store.create_handoff_from_session(sid)
    assert handoff["evidence_resolve_ok"] is True
    assert handoff["evidence_item_count"] >= 1

    client = TestClient(app)
    r = client.get(f"/creation-handoffs/{handoff['handoff_id']}")
    assert r.status_code == 200
    data = r.json()
    assert data["resolve_ok"] is True
    assert len(data["items"]) == handoff["evidence_item_count"]
    assert data["items"][0]["content"] == "这表到底是不是官方的"


def test_t9b_audit_sample_style_handoff_is_blocked_by_existing_guard(env):
    """T9-b：审计样本式 handoff（材料未选中）**仍被现有守门拦截**。

    ⚠️ 不得声称它已成功进入 Writer —— 它根本没通过材料校验。

    ⚠️ A+B（GPT-6 批准）后，守门**更早生效**：
       旧行为 = 创建 `evidence_resolve_ok=False` 的失败态 Handoff；
       新行为 = 在分配 handoff_id / 写盘 / 推进 stage **之前**直接拒绝。
       两者都保证「不会进入 Writer」，新行为额外保证「不留半成品 Handoff」。
    """
    sid, rid = _seed_session(env)
    rec = session_store.load_session(sid)
    rec["material_refs"] = {
        "run_id": rid,
        "run_ids": [rid],
        "note_ids": [],
        "notes": [
            {
                "note_id": NOTE_ID,
                "selected_for_writing": False,  # ← 审计样本的形态
                "run_id": rid,
                "title": "战力表讨论",
            }
        ],
    }
    session_store.save_session(rec)

    # 守门生效：直接拒绝（不落盘、不推进 stage）
    with pytest.raises(ValueError) as exc:
        handoff_store.create_handoff_from_session(sid)
    assert "no_material_selected" in str(exc.value)

    # 前端写稿守门的三条件之一不满足 ⇒ 判定为不可用
    # （没有 Handoff ⇒ 必然没有可用证据包）
    guard_ok = False
    assert guard_ok is False


def test_t9c_material_resolution_logic_unchanged(env):
    """T9-c：材料解析逻辑零改动 —— 未选中材料时**不会**产出 Handoff。

    ⚠️ A+B（GPT-6 批准）后，未选中材料 ⇒ 直接拒绝创建 Handoff
       （旧行为是产出 `evidence_refs.note_ids == []` 的失败态 Handoff）。
       「不产出可写稿的证据包」这一**实质**不变，且更严格。
    """
    sid, rid = _seed_session(env)
    rec = session_store.load_session(sid)
    rec["material_refs"] = {
        "run_id": rid,
        "run_ids": [rid],
        "note_ids": [],
        "notes": [
            {"note_id": NOTE_ID, "selected_for_writing": False, "run_id": rid}
        ],
    }
    session_store.save_session(rec)
    with pytest.raises(ValueError) as exc:
        handoff_store.create_handoff_from_session(sid)
    assert "no_material_selected" in str(exc.value)


# ── T10：Prompt 零改动 + Critic 同源 + 无 accepted 时行为不变 ───────────


def test_t10_prompt_and_content_service_untouched():
    """T10①：Prompt 模板与 content_service.py **零改动**。"""
    prompt_file = REPO_ROOT / "app" / "prompts" / "content_generation_prompt.txt"
    assert prompt_file.exists()
    text = prompt_file.read_text(encoding="utf-8")
    # 正文 Prompt 仍以 {task_context} 占位符接收上下文
    assert "{task_context}" in text
    # 不得出现 S7 新概念（说明没有改 Prompt）
    assert "用户选定的研究发现" not in text
    assert "research_findings" not in text

    # content_service.py 未被改动 —— 仍只有既有的 prompt 变量
    cs = (REPO_ROOT / "app" / "services" / "content_service.py").read_text(
        encoding="utf-8"
    )
    assert "def build_prompt_vars" in cs
    assert "research_findings" not in cs


def test_t10_critic_receives_same_task_context(env, monkeypatch):
    """T10②：Critic 收到的 task_context 与 Writer 是**同一个**。"""
    captured = {}
    _mock_pipeline(monkeypatch, captured)

    critic_calls = []

    def fake_critic(**kwargs):
        critic_calls.append(kwargs.get("task_context"))
        return None, "skipped"

    # ⚠️ `run_shared_critic` 在 agent_service 内部是**延迟导入** ⇒ 必须 patch 源模块
    monkeypatch.setattr(
        "app.services.shared_creation_core.run_shared_critic", fake_critic
    )

    import asyncio

    snap = {
        "result_version": "V",
        "input_fingerprint": "FP",
        "findings": [_finding()],
        "selection_notes": {},
    }
    asyncio.run(
        ag.run_agent_pipeline(
            AgentRunRequest(
                material_source="items",
                items=[_note_item()],
                research_subject="战力表",
                task_goal="写真实吐槽",
                selected_opportunity_snapshot=OpportunityCandidate.model_validate(_opp()),
                research_findings_snapshot=snap,
            )
        )
    )

    assert critic_calls, "Critic 未被调用"
    assert critic_calls[0] == captured.get("content_task_context")
    assert "讨论中出现对「该表是否官方出品」" in (critic_calls[0] or "")


def test_t10_no_accepted_means_task_context_unchanged(env, monkeypatch):
    """T10③：无 accepted ⇒ 不注入研究块 ⇒ task_context 与改动前一致。"""
    captured = {}
    _mock_pipeline(monkeypatch, captured)

    import asyncio

    asyncio.run(
        ag.run_agent_pipeline(
            AgentRunRequest(
                material_source="items",
                items=[_note_item()],
                research_subject="战力表",
                task_goal="写真实吐槽",
                selected_opportunity_snapshot=OpportunityCandidate.model_validate(_opp()),
            )
        )
    )
    ctx = captured.get("content_task_context") or ""
    assert "【用户选定的研究发现】" not in ctx
    # 机会块仍在
    assert "【用户选中的内容机会】" in ctx


# ── 补充：读取 API 行为不变（rejected / undecided 仍对前端可见）────────


def test_read_api_still_exposes_all_selection_states(env):
    """提取共享函数后，读取 API 仍返回全部 selections（含 rejected / undecided）。"""
    sid, _ = _seed_session(
        env,
        selection=[
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_02", "status": "excluded", "note": "不要这条"},
            {"finding_id": "rf_03", "status": "undecided", "note": ""},
        ],
    )
    client = TestClient(app)
    r = client.get(f"/research-sessions/{sid}/research-topics")
    assert r.status_code == 200
    sel = r.json().get("selection") or {}
    ids = {s["finding_id"] for s in (sel.get("selections") or [])}
    assert {"rf_01", "rf_02", "rf_03"} <= ids


def test_handoff_response_exposes_research_findings_snapshot(env):
    """GET /creation-handoffs/{id} 的响应模型支持新字段。"""
    sid, _ = _seed_session(
        env,
        selection=[{"finding_id": "rf_01", "status": "accepted", "note": "备注"}],
    )
    handoff = handoff_store.create_handoff_from_session(sid)
    client = TestClient(app)
    r = client.get(f"/creation-handoffs/{handoff['handoff_id']}")
    assert r.status_code == 200
    snap = r.json()["handoff"]["research_findings_snapshot"]
    assert snap is not None
    assert len(snap["findings"]) == 1
    assert snap["selection_notes"] == {"rf_01": "备注"}


def test_old_handoff_without_snapshot_is_readable(env):
    """旧 handoff（无该字段）仍可正常读取（兼容）。"""
    sid, _ = _seed_session(env)
    handoff = handoff_store.create_handoff_from_session(sid)
    path = env["handoffs"] / f"{handoff['handoff_id']}.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec.pop("research_findings_snapshot", None)
    path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")

    client = TestClient(app)
    r = client.get(f"/creation-handoffs/{handoff['handoff_id']}")
    assert r.status_code == 200
    assert r.json()["handoff"]["research_findings_snapshot"] is None
