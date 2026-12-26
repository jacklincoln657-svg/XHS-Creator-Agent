"""A+B：真实**隔离** Session E2E 验收（GPT-6 指定）。

## 为什么要有这个文件

单元测试证明的是「单个函数的行为」；
本文件证明的是「**整条交互链**在**真实持久化 Session** 上成立」——
从选材切换 → 研究身份不变 → 快照完整 → Handoff 内容正确。

## 隔离要求（GPT-6 明确要求）

- ⚠️ **不污染现有 S8 Session** —— 本文件在 `tmp_path` 下建**全新** Session。
- Session 结构与 S8 案例一致：**20 篇材料 + accepted Finding（含反例）+ 有效研究结果**。

## 验收序列（GPT-6 指定）

| 步骤 | 操作 | 断言 |
|---|---|---|
| 1 | 20 篇全选 | 记录基线：note_ids(20) / 指纹 / freshness / result_version / accepted / 快照 |
| 2 | 选 5 篇 | note_ids 仍 20；指纹同；freshness=fresh；result_version 同；快照逐字节同 |
| 3 | 改 3 篇 | 同上 |
| 4 | 全部取消 | 研究结果仍有效；**Handoff 被阻止**（`no_material_selected`） |
| 5 | 重选 5 篇 | 恢复正常 |
| 6 | 创建 Handoff | evidence_refs.note_ids 恰好 5 篇；Session 仍 20 篇；**反例未丢失** |

## 运行

```bash
python -m pytest tests/test_s8_ab_isolated_session_e2e.py -v
```
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.research import handoff_store, session_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research.material_selection_service import (
    update_material_selection,
)
from app.services.research.research_read_service import read_research_topics
from app.services.research.research_topics_service import (
    compute_current_input_fingerprint,
)
from app.services.research.run_store import (
    create_run_record,
    new_run_id,
    save_result,
)

TOTAL = 20
PICKED = 5
FINAL = 3


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """**全新**隔离存储 —— 绝不碰现有 S8 Session。"""
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)
    return {"sessions": sdir, "handoffs": hdir, "runs": rdir, "notes": ndir}


def _brief() -> dict:
    return {
        "status": "ready",
        "subject": "某游戏角色争议",
        "domain": "游戏",
        "task_goal": "研究角色争议",
        "content_angle": "",
        "search_keywords": ["角色 争议"],
        "creation_goal": "写一篇面向新玩家的角色争议梳理",
    }


def _make_run(n: int) -> tuple[str, list[str]]:
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=_brief())
    note_ids = [f"{i:024x}" for i in range(n)]
    save_result(
        rid,
        {
            "target_count": n,
            "count": n,
            "used_keywords": [],
            "items": [
                {
                    "title": f"笔记{i}",
                    "content": f"这是第 {i} 篇笔记的正文内容。",
                    "author": f"作者{i}",
                    "likes": i,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                    "url": f"https://www.xiaohongshu.com/explore/{nid}",
                }
                for i, nid in enumerate(note_ids)
            ],
        },
    )
    return rid, note_ids


def _make_session_with_finding(note_ids: list[str], run_id: str) -> str:
    """建立 S8 案例同构 Session：20 篇材料 + 1 条 accepted Finding（含反例）。"""
    sess = session_store.create_session(user_goal_raw="研究一下角色争议")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": _brief(),
            "stage": "evidence_ready",
            "append_run_id": run_id,
            "material_refs": {
                "run_id": run_id,
                "run_ids": [run_id],
                "note_ids": list(note_ids),
                "notes": [
                    {
                        "note_id": nid,
                        "crawl_phase": "exploratory",
                        "selected_for_writing": True,
                        "run_id": run_id,
                    }
                    for nid in note_ids
                ],
            },
        },
    )
    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # ⚠️ **必须在算指纹之前写入** ——
    #    `_input_fingerprint` 纳入 `intent_pack.confirmed_title` / `confirmed_angle`
    #    ⇒ 先算指纹后加 intent_pack ⇒ 指纹与当前 session 不一致
    #    ⇒ 读取路径判 `result_version_conflict`（实测）。
    task_id = "task_test_s8_ab_e2e"
    direction = "角色争议视角"
    rec = session_store.load_session(sid)
    rec["research_task_id"] = task_id
    rec["research_authorization"] = research_authorization.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=run_id,
        material_mode="new_crawl",
        source="test",
    )
    rec["intent_pack"] = bind_creation_commit_task(
        {"confirmed_title": direction, "confirmed_angle": "正反对比"},
        task_id=task_id,
        fresh=True,
    )
    rec["deep_dive"] = {"direction": direction, "task_id": task_id}
    rec["selected_opportunity"] = {
        "preview_id": None,
        "index": 0,
        "title": direction,
        "snapshot": {"title": direction, "summary": "快照"},
    }
    session_store.save_session(rec)

    # 造研究结果 + accepted 选择（含反例）
    fp = compute_current_input_fingerprint(session_store.load_session(sid))
    version = "e2e-version-1"
    session_store.patch_session(
        sid,
        {
            "research_topics_result_version": version,
            "research_topics_input_fingerprint": fp,
            "research_topics": {
                "summary": "研究摘要",
                "findings": [
                    {
                        "finding_id": "rf_01",
                        "title": "角色塑造存在明显分歧",
                        "finding": "玩家对该角色的评价分化明显",
                        "why": "多个来源提到类似观点",
                        "limits": "仅覆盖部分样本",
                        "confidence_text": "证据有限（存在反例）",
                        "note_count": 3,
                        "evidence_count": 3,
                        "supporting_evidence": [
                            {
                                "note_id": note_ids[0],
                                "kind": "body",
                                "locator": "L1",
                                "excerpt": f"支持摘录A-{note_ids[0][:6]}",
                            },
                            {
                                "note_id": note_ids[1],
                                "kind": "body",
                                "locator": "L2",
                                "excerpt": f"支持摘录B-{note_ids[1][:6]}",
                            },
                        ],
                        "counter_evidence": [
                            {
                                "note_id": note_ids[TOTAL - 1],
                                "kind": "body",
                                "locator": "L3",
                                "excerpt": f"反例摘录C-{note_ids[-1][:6]}",
                            }
                        ],
                    }
                ],
                "scope": {},
                "limits": [],
                "degraded": [],
                "note_ids_used": note_ids[:3],
            },
            "research_findings_selection": {
                "result_version": version,
                "input_fingerprint": fp,
                "selections": [{"finding_id": "rf_01", "status": "accepted"}],
            },
        },
    )
    return sid


# ── 辅助 ────────────────────────────────────────────────────────────────────


def _snapshot(sid: str):
    return handoff_store.build_research_findings_snapshot(session_store.load_session(sid))


def _status(sid: str):
    """读研究结果状态（`freshness` / `result_version`）。

    ⚠️ `freshness` 在 **`read_research_topics`** 的响应里（`ResearchTopicsReadResponse`），
    **不在** `read_research_status`（后者只有 status / has_result 等）。
    """
    return read_research_topics(sid)


def _assert_research_identity_intact(sid: str, baseline: dict, label: str) -> None:
    """研究身份六项不变：note_ids / 指纹 / freshness / result_version / accepted / 快照。"""
    sess = session_store.load_session(sid)
    refs = sess["material_refs"]
    assert refs["note_ids"] == baseline["note_ids"], f"{label}: 研究材料集合变了"
    assert refs["run_id"] == baseline["run_id"], f"{label}: run_id 变了"
    assert refs["run_ids"] == baseline["run_ids"], f"{label}: run_ids 变了"
    assert (
        compute_current_input_fingerprint(sess) == baseline["fingerprint"]
    ), f"{label}: 研究指纹变了"
    assert (
        sess["research_topics_result_version"] == baseline["result_version"]
    ), f"{label}: result_version 变了"
    st = _status(sid)
    assert st.freshness == "fresh", f"{label}: freshness 变成了 {st.freshness}"
    assert _snapshot(sid) == baseline["snapshot"], f"{label}: Finding 快照变了"


# ── 主验收序列 ──────────────────────────────────────────────────────────────


def test_isolated_session_material_selection_flow(isolated):
    """GPT-6 指定的 6 步验收序列。"""
    run_id, note_ids = _make_run(TOTAL)
    sid = _make_session_with_finding(note_ids, run_id)

    # ── 步骤 1：基线（20 篇全选）────────────────────────────────────────
    sess = session_store.load_session(sid)
    baseline = {
        "note_ids": list(sess["material_refs"]["note_ids"]),
        "run_id": sess["material_refs"]["run_id"],
        "run_ids": list(sess["material_refs"]["run_ids"]),
        "fingerprint": compute_current_input_fingerprint(sess),
        "result_version": sess["research_topics_result_version"],
        "snapshot": _snapshot(sid),
    }
    assert len(baseline["note_ids"]) == TOTAL
    assert baseline["snapshot"] is not None
    assert len(baseline["snapshot"]["findings"][0]["counter_evidence"]) == 1, (
        "前置：反例必须存在"
    )
    assert _status(sid).freshness == "fresh"

    # ── 步骤 2：选 5 篇 ────────────────────────────────────────────────
    res = update_material_selection(sid, note_ids[:PICKED])
    assert res["selected_count"] == PICKED
    assert res["total_count"] == TOTAL
    assert res["selected_note_ids"] == note_ids[:PICKED]
    _assert_research_identity_intact(sid, baseline, "步骤2（20→5）")

    # ── 步骤 3：改 3 篇 ────────────────────────────────────────────────
    res = update_material_selection(sid, note_ids[:FINAL])
    assert res["selected_count"] == FINAL
    _assert_research_identity_intact(sid, baseline, "步骤3（5→3）")

    # ── 步骤 4：全部取消 ───────────────────────────────────────────────
    res = update_material_selection(sid, [])
    assert res["selected_count"] == 0
    assert res["total_count"] == TOTAL
    _assert_research_identity_intact(sid, baseline, "步骤4（3→0）")
    # 研究结果仍然有效
    assert _status(sid).freshness == "fresh"

    # Handoff 必须被**真正阻止**（不分配 ID、不写盘、不推进 stage）
    handoffs_before = len(list((isolated["handoffs"]).glob("*.json")))
    stage_before = session_store.load_session(sid).get("stage")
    with pytest.raises(ValueError) as exc:
        handoff_store.create_handoff_from_session(sid)
    assert "no_material_selected" in str(exc.value)
    assert len(list((isolated["handoffs"]).glob("*.json"))) == handoffs_before, (
        "被阻止时不得写 Handoff 文件"
    )
    assert session_store.load_session(sid).get("stage") == stage_before, (
        "被阻止时不得推进 stage"
    )

    # ── 步骤 5：重选 5 篇 ──────────────────────────────────────────────
    res = update_material_selection(sid, note_ids[:PICKED])
    assert res["selected_count"] == PICKED
    _assert_research_identity_intact(sid, baseline, "步骤5（0→5）")

    # ── 步骤 6：创建 Handoff ───────────────────────────────────────────
    handoff = handoff_store.create_handoff_from_session(sid)
    assert handoff["evidence_refs"]["note_ids"] == note_ids[:PICKED], (
        "evidence_refs 必须恰好是勾选的 5 篇"
    )
    assert handoff["evidence_resolve_ok"] is True
    # Session 仍持有 20 篇研究材料
    sess_after = session_store.load_session(sid)
    assert len(sess_after["material_refs"]["note_ids"]) == TOTAL, (
        "Session 必须仍持有 20 篇研究材料"
    )
    # 反例未丢失
    snap = handoff["research_findings_snapshot"]
    assert snap is not None
    assert len(snap["findings"][0]["counter_evidence"]) == 1, (
        "反例不得因用户只勾选部分支持材料而丢失"
    )
    # 研究身份最终仍不变
    _assert_research_identity_intact(sid, baseline, "步骤6（创建 Handoff 后）")


def test_isolated_session_does_not_touch_existing_sessions(isolated):
    """⚠️ 隔离性：新建 Session 不得影响其它 Session 的材料状态。"""
    run_a, notes_a = _make_run(TOTAL)
    run_b, notes_b = _make_run(TOTAL)
    sid_a = _make_session_with_finding(notes_a, run_a)
    sid_b = _make_session_with_finding(notes_b, run_b)

    update_material_selection(sid_a, notes_a[:PICKED])

    refs_b = session_store.load_session(sid_b)["material_refs"]
    assert len(refs_b["note_ids"]) == TOTAL
    assert all(
        n["selected_for_writing"] for n in refs_b["notes"]
    ), "另一个 Session 的选材状态不得被影响"


def test_isolated_handoff_file_content_is_valid_json(isolated):
    """落盘的 Handoff 必须是完整合法 JSON（含快照与证据引用）。"""
    run_id, note_ids = _make_run(TOTAL)
    sid = _make_session_with_finding(note_ids, run_id)
    update_material_selection(sid, note_ids[:PICKED])

    handoff = handoff_store.create_handoff_from_session(sid)
    path = isolated["handoffs"] / f"{handoff['handoff_id']}.json"
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["evidence_refs"]["note_ids"] == note_ids[:PICKED]
    assert data["research_findings_snapshot"]["findings"][0]["finding_id"] == "rf_01"
    assert len(data["research_findings_snapshot"]["findings"][0]["counter_evidence"]) == 1
