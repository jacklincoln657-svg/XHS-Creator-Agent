# -*- coding: utf-8 -*-
"""A′：研究发现**多选持久化**的 API 级往返 + Handoff 完整性测试。

## 缺陷背景

后端 `research_read_service.save_selection()` 的语义是**整单替换**
（提交的 `selections` **整体覆盖**已存的选择）。

⚠️ 而前端原本**只提交当前点击的那一条** ⇒ 用户确认第 2 条发现时，
第 1 条的选择被**静默抹掉**（用户数据丢失）。

| 用户操作 | 前端提交 | 后端保存结果 |
|---|---|---|
| 确认 `rf_01` | `[rf_01]` | `[rf_01]` |
| 再确认 `rf_02` | `[rf_02]` | **`[rf_02]`** ← `rf_01` 丢失 |

页面文案明确承诺「**可以多选**」⇒ 必须兑现。

## A′ 方案（前端合并，**后端零改动**）

提交时先读回**服务端真实**的选择集合，只替换当前这一条，
其余原样保留 ⇒ 提交**完整集合**给后端。

⚠️ 后端的「整单校验 + 原子替换」契约**完全保留** ——
    改的是前端提交**内容**的完整性，不是后端写入语义。

## 本文件覆盖的三项指定验证

| # | 要求 | 场景 |
|---|---|---|
| 1 | 连续确认 `rf_01`、`rf_02`，**两条都必须保留** | `test_a1_confirm_two_findings_both_preserved` |
| 2 | 将 `rf_02` 改为暂不采用，`rf_01` **仍保持 accepted** | `test_a2_change_one_keeps_other_accepted` |
| 3 | 最终 Handoff，两个已确认 Finding 的**证据和反例都完整保留** | `test_a3_handoff_keeps_both_findings_with_counter` |

## 纪律

⚠️ 本文件**只读**生产代码断言**可观察行为**，不预设实现方案。
⚠️ 前端合并逻辑本身由 `tests/front/research_view_selection_merge.test.mjs` 覆盖。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.services.research import handoff_store, session_store
from app.services.research.run_store import (
    create_run_record,
    new_run_id,
    save_result,
)


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def api_root(tmp_path, monkeypatch):
    """把会话 / 交接 / run / note 存储指向临时目录，并给出真实 TestClient。"""
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)

    from app.main import app

    return {
        "client": TestClient(app),
        "sessions": sdir,
        "handoffs": hdir,
    }


def _ready_brief() -> dict:
    return {
        "status": "ready",
        "subject": "多选题材",
        "domain": "域",
        "task_goal": "任务目标",
        "content_angle": "",
        "search_keywords": ["k1"],
        "confidence": "medium",
        "creation_goal": "写一篇稿子",
    }


def _make_run_with_notes(n: int = 6) -> tuple[str, list[str]]:
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=_ready_brief())
    note_ids = [f"{i:024x}" for i in range(n)]
    items = [
        {
            "title": f"笔记{i}",
            "content": f"正文{i}",
            "author": "作者",
            "likes": i,
            "favorites": 0,
            "comments": 0,
            "tags": [],
            "url": f"https://www.xiaohongshu.com/explore/{nid}",
        }
        for i, nid in enumerate(note_ids)
    ]
    save_result(
        rid,
        {"target_count": n, "count": n, "used_keywords": [], "items": items},
    )
    return rid, note_ids


def _finding(fid: str, title: str, sup: int, counter: int) -> dict:
    """一条研究发现（契约严格匹配 `ResearchFinding`）。

    ⚠️ `kind` 只能是 `body` / `comment`；`locator` 是定位串（不是 `evidence_id`）。
    """
    return {
        "finding_id": fid,
        "title": title,
        "finding": f"{title} 的结论",
        "why": "多个来源提到类似观点",
        "limits": "仅覆盖部分样本",
        "confidence_text": "证据有限（存在反例）",
        "note_count": sup + counter,
        "evidence_count": sup + counter,
        "supporting_evidence": [
            {
                "note_id": f"{i:024x}",
                "kind": "body",
                "locator": f"L{i}",
                "excerpt": f"{title} 支持 {i}",
            }
            for i in range(sup)
        ],
        "counter_evidence": [
            {
                "note_id": f"{100 + i:024x}",
                "kind": "body",
                "locator": f"C{i}",
                "excerpt": f"{title} 反例 {i}",
            }
            for i in range(counter)
        ],
    }


def _seed_session_with_findings(*, note_ids, run_id, sid) -> str:
    """造一个带 2 条研究发现（各有支持证据，各带 1 条反例）的会话。"""
    rec = {
        "research_session_id": sid,
        "user_goal_raw": "多选走查",
        "stage": "evidence_ready",
        "messages": [],
        "research_brief": _ready_brief(),
        "material_refs": {
            "run_id": run_id,
            "run_ids": [run_id],
            "note_ids": list(note_ids),
            "notes": [
                {"note_id": nid, "crawl_phase": "exploratory", "selected_for_writing": True}
                for nid in note_ids
            ],
        },
        "research_topics": {
            "summary": "总结",
            "findings": [
                _finding("rf_01", "发现一", sup=2, counter=1),
                _finding("rf_02", "发现二", sup=2, counter=1),
            ],
            "scope": {},
            "limits": [],
            "degraded": [],
            "note_ids_used": list(note_ids),
        },
        "research_topics_result_version": "V_AP",
    }
    session_store.save_session(rec)
    # ⚠️ 指纹必须用**真实的公开封装**算出来 ⇒ 天然 fresh
    #    （否则 `save_selection()` 的第 ③④ 项校验会判 stale ⇒ 409）
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )

    rec = session_store.load_session(sid)
    rec["research_topics_input_fingerprint"] = compute_current_input_fingerprint(rec)
    session_store.save_session(rec)
    return sid


def _selections(client: TestClient, sid: str) -> dict:
    """读回服务端真实的选择集合（`{ finding_id: status }`）。"""
    s = session_store.load_session(sid)
    sel = s.get("research_findings_selection") or {}
    out = {}
    for item in sel.get("selections") or []:
        out[str(item.get("finding_id"))] = str(item.get("status"))
    return out


def _read_selection(client: TestClient, sid: str) -> dict:
    """通过真实 API 读取研究结果里的选择（前端实际看到的形态）。"""
    r = client.get(f"/research-sessions/{sid}/research-topics")
    assert r.status_code == 200, r.text
    body = r.json()
    return body.get("selection") or {}


def _submit(client: TestClient, sid: str, version: str, selections: list):
    return client.patch(
        f"/research-sessions/{sid}",
        json={
            "research_findings_selection": {
                "result_version": version,
                "selections": selections,
            }
        },
    )


# ── 场景 1：连续确认两条，两条都必须保留 ─────────────────────────────────


def test_a1_confirm_two_findings_both_preserved(api_root):
    """① 连续确认 `rf_01`、`rf_02` ⇒ **两条都必须保留**。

    模拟 A′ 前端行为：每次提交**完整集合**（只替换当前那条）。
    """
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="c" * 32
    )

    # 第一次：确认 rf_01
    r1 = _submit(
        client,
        sid,
        "V_AP",
        [{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    assert r1.status_code == 200, r1.text
    assert _selections(client, sid) == {"rf_01": "accepted"}

    # 第二次：确认 rf_02（A′ 合并后应带上 rf_01）
    r2 = _submit(
        client,
        sid,
        "V_AP",
        [
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_02", "status": "accepted", "note": ""},
        ],
    )
    assert r2.status_code == 200, r2.text

    got = _selections(client, sid)
    assert got.get("rf_01") == "accepted", f"rf_01 丢失：{got}"
    assert got.get("rf_02") == "accepted", f"rf_02 未生效：{got}"
    assert len(got) == 2, f"应恰好两条：{got}"

    # API 读回（前端实际看到的）也必须两条都在
    sel = _read_selection(client, sid)
    ids = {str(x.get("finding_id")) for x in (sel.get("selections") or [])}
    assert ids == {"rf_01", "rf_02"}, f"API 读取丢失了选择：{ids}"


def test_a1b_old_behavior_would_lose_first_finding(api_root):
    """⚠️ **反证**：只提交当前一条 ⇒ 确实会丢失（证明缺陷真实存在）。

    ⇒ 这条测试锁住「缺陷的根因」：后端是**整单替换**语义。
    """
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="d" * 32
    )

    _submit(client, sid, "V_AP", [{"finding_id": "rf_01", "status": "accepted", "note": ""}])
    _submit(client, sid, "V_AP", [{"finding_id": "rf_02", "status": "accepted", "note": ""}])

    got = _selections(client, sid)
    assert got == {"rf_02": "accepted"}, (
        "⚠️ 后端语义已变（不再是整单替换）—— A′ 的前提需重新评估"
    )


# ── 场景 2：改一条，另一条仍 accepted ────────────────────────────────────


def test_a2_change_one_keeps_other_accepted(api_root):
    """② 将 `rf_02` 改为暂不采用 ⇒ `rf_01` **仍保持 accepted**。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="e" * 32
    )

    # 先两条都 accepted
    _submit(
        client,
        sid,
        "V_AP",
        [
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_02", "status": "accepted", "note": ""},
        ],
    )
    assert _selections(client, sid) == {"rf_01": "accepted", "rf_02": "accepted"}

    # 把 rf_02 改为暂不采用（rf_01 原样带上）
    r = _submit(
        client,
        sid,
        "V_AP",
        [
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_02", "status": "excluded", "note": ""},
        ],
    )
    assert r.status_code == 200, r.text

    got = _selections(client, sid)
    assert got.get("rf_01") == "accepted", f"rf_01 必须保持 accepted：{got}"
    assert got.get("rf_02") == "excluded", f"rf_02 必须变成 excluded：{got}"


def test_a2b_note_is_preserved_on_other_findings(api_root):
    """其它条目的 `note` 备注必须原样保留（合并不能丢备注）。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="f" * 32
    )

    _submit(
        client,
        sid,
        "V_AP",
        [{"finding_id": "rf_01", "status": "accepted", "note": "这条很重要"}],
    )
    _submit(
        client,
        sid,
        "V_AP",
        [
            {"finding_id": "rf_01", "status": "accepted", "note": "这条很重要"},
            {"finding_id": "rf_02", "status": "accepted", "note": ""},
        ],
    )
    s = session_store.load_session(sid)
    notes = {
        x["finding_id"]: x.get("note")
        for x in (s["research_findings_selection"]["selections"])
    }
    assert notes.get("rf_01") == "这条很重要", f"备注丢失：{notes}"


# ── 场景 3：Handoff 保留两条发现的证据与反例 ─────────────────────────────


def test_a3_handoff_keeps_both_findings_with_counter(api_root):
    """③ 最终 Handoff：两个已确认 Finding 的**证据和反例都完整保留**。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="a" * 32
    )

    # 两条都 accepted
    r = _submit(
        client,
        sid,
        "V_AP",
        [
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_02", "status": "accepted", "note": ""},
        ],
    )
    assert r.status_code == 200, r.text

    # 创建 Handoff
    hr = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert hr.status_code == 200, hr.text
    hid = hr.json()["handoff_id"]

    rec = json.loads(
        (api_root["handoffs"] / f"{hid}.json").read_text(encoding="utf-8")
    )
    snap = rec.get("research_findings_snapshot") or {}
    findings = snap.get("findings") or []
    ids = {str(f.get("finding_id")) for f in findings}
    assert ids == {"rf_01", "rf_02"}, f"Handoff 快照必须含两条发现：{ids}"

    by_id = {str(f.get("finding_id")): f for f in findings}
    for fid in ("rf_01", "rf_02"):
        f = by_id[fid]
        assert len(f.get("supporting_evidence") or []) == 2, (
            f"{fid} 的支持证据丢失"
        )
        assert len(f.get("counter_evidence") or []) == 1, (
            f"{fid} 的**反例**丢失"
        )


def test_a3b_handoff_material_count_matches_selection(api_root):
    """Handoff 的材料仍只来自被勾选的材料（选材与发现选择互不影响）。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="b" * 32
    )

    # 只保留前 2 篇材料（专用接口是 **PATCH**）
    mr = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": note_ids[:2]},
    )
    assert mr.status_code == 200, mr.text

    _submit(
        client,
        sid,
        "V_AP",
        [
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_02", "status": "accepted", "note": ""},
        ],
    )

    hr = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert hr.status_code == 200, hr.text
    hid = hr.json()["handoff_id"]
    rec = json.loads(
        (api_root["handoffs"] / f"{hid}.json").read_text(encoding="utf-8")
    )
    assert len((rec.get("evidence_refs") or {}).get("note_ids") or []) == 2
    assert len((rec.get("research_findings_snapshot") or {}).get("findings") or []) == 2


# ── 场景 4：409 / 422 机制未改变 ──────────────────────────────────────────


def test_a4_version_conflict_still_409(api_root):
    """A′ **不得**改变 409 版本冲突机制。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="9" * 32
    )

    r = _submit(
        client,
        sid,
        "V_WRONG",
        [{"finding_id": "rf_01", "status": "accepted", "note": ""}],
    )
    assert r.status_code == 409, f"版本不符必须是 409，实际 {r.status_code}"
    assert _selections(client, sid) == {}, "冲突时不得写入任何选择"


def test_a4b_unknown_finding_id_still_422(api_root):
    """A′ **不得**改变 422 unknown_finding_id 机制（整单校验）。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(6)
    sid = _seed_session_with_findings(
        note_ids=note_ids, run_id=rid, sid="8" * 32
    )

    r = _submit(
        client,
        sid,
        "V_AP",
        [
            {"finding_id": "rf_01", "status": "accepted", "note": ""},
            {"finding_id": "rf_NOPE", "status": "accepted", "note": ""},
        ],
    )
    assert r.status_code == 422, f"未知 finding_id 必须是 422，实际 {r.status_code}"
    assert _selections(client, sid) == {}, "整单校验失败 ⇒ 不得部分写入"
