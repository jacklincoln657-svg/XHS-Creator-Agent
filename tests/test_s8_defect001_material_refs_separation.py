"""S8_DEFECT_001 修复验证：研究材料集合不得被写稿选材覆盖（方案 A + C）。

## 缺陷

创建 Handoff 时，`create_handoff_from_session` 把只含写稿素材的 `evidence_refs`
整体写回 Session 的 `material_refs`，导致：

- `material_refs.note_ids` 从 20 篇（研究材料全集）缩减为 5 篇（写稿选材）
- 研究输入指纹变化 → `freshness` 由 `fresh` 变 `stale`
- 同一 Session 第二次创建 Handoff 必然 409 `result_version_conflict`

另有同类语义混淆：`apply_kept_notes_to_refs` 在 refs 缺 `note_ids` 键时
会把研究集合替换成 `kept_ids`。

## 修复

- **方案 A**：`handoff_store.create_handoff_from_session` 只把写稿选材集合
  合并成 `notes[].selected_for_writing` 标记，**保留** `note_ids` / `run_ids` / `run_id`。
- **方案 C**：`material_chat_service.apply_kept_notes_to_refs` 永不触碰 `refs["note_ids"]`。

## 本文件覆盖（对应 GPT-6 裁定「三、必须测试」）

1. 研究材料 20 篇 / 写稿选择 5 篇 → evidence_refs=5，material_refs.note_ids=20
2. 创建 Handoff 前后：指纹不变、freshness 仍 fresh、accepted 与 result_version 不变
3. 同一 Session 连续创建两次 Handoff 均成功
4. material-chat 保留材料：三种 note_ids 情况都不替换研究集合
5. 回归 S7：research_findings_snapshot 正常交接
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.research import handoff_store, material_chat_service, session_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research.run_store import (
    create_run_record,
    new_run_id,
    save_result,
)


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def session_root(tmp_path, monkeypatch):
    """把会话/交接/运行/笔记存储指向临时目录。"""
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)
    return {
        "sessions": sdir,
        "handoffs": hdir,
        "runs": rdir,
        "notes": ndir,
    }


def _ready_brief() -> dict:
    return {
        "status": "ready",
        "subject": "主题",
        "domain": "域",
        "task_goal": "任务目标",
        "content_angle": "",
        "search_keywords": ["k1"],
    }


def _make_run_with_notes(n: int = 20) -> tuple[str, list[str]]:
    """建一个含 n 篇材料的 run，返回 (run_id, note_ids)。"""
    rid = new_run_id()
    create_run_record(
        run_id=rid, request_payload={}, research_brief=_ready_brief()
    )
    note_ids = [f"{i:024x}" for i in range(n)]
    items = []
    for i, nid in enumerate(note_ids):
        items.append(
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
        )
    save_result(
        rid,
        {
            "target_count": n,
            "count": n,
            "used_keywords": [],
            "items": items,
        },
    )
    return rid, note_ids


def _make_session_with_materials(
    note_ids: list[str],
    *,
    selected: list[str],
    run_id: str,
    session_id: str,
) -> None:
    """建一个 Session：研究材料 = note_ids 全集，写稿选材 = selected。

    ⚠️ **S8 批次 4 / 4.5 门禁对齐（2026-12-03）**
    批次 4 加了「当前任务创作承诺」门禁、批次 4.5 加了「写稿就绪」门禁
    ⇒ 会话必须具备四样才能走到被测逻辑：
    有效授权（带 `task_id`）/ 方向已确认 / 承诺绑定当前任务 / 第二轮已完成。
    ⚠️ 这里用**生产代码的构造器**（`build_authorization` / `bind_creation_commit_task`），
    避免手写字段名与真实结构漂移。
    """
    session_store.patch_session(
        session_id,
        {
            "research_brief": _ready_brief(),
            "stage": "materials_ready",
            "append_run_id": run_id,
            "material_refs": {
                "run_id": run_id,
                "run_ids": [run_id],
                "note_ids": list(note_ids),
                "notes": [
                    {
                        "note_id": nid,
                        "crawl_phase": "exploratory",
                        "selected_for_writing": nid in set(selected),
                        "run_id": run_id,
                    }
                    for nid in note_ids
                ],
            },
        },
    )

    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    task_id = "task_test_defect001"
    direction = "真实吐槽角度"
    rec = session_store.load_session(session_id)
    rec["research_task_id"] = task_id
    rec["research_authorization"] = research_authorization.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=run_id,
        material_mode="new_crawl",
        source="test",
    )
    rec["intent_pack"] = bind_creation_commit_task(
        {"confirmed_title": direction, "confirmed_angle": "新人视角"},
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


# ── 测试 1：研究材料 20 篇 / 写稿选择 5 篇 ─────────────────────────────────


def test_handoff_evidence_is_5_but_session_keeps_20(session_root):
    """核心：Handoff 证据包只含 5 篇写稿素材；Session 研究集合仍 20 篇。"""
    rid, note_ids = _make_run_with_notes(20)
    selected = note_ids[:5]

    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=selected, run_id=rid, session_id=sid
    )

    handoff = handoff_store.create_handoff_from_session(sid)

    # Handoff 自身：只含用户选中的 5 篇
    assert handoff["evidence_refs"]["note_ids"] == selected
    assert handoff["evidence_item_count"] == 5
    assert handoff["evidence_resolve_ok"] is True

    # Session：研究材料集合不变
    after = session_store.load_session(sid)
    refs = after["material_refs"]
    assert refs["note_ids"] == note_ids, "研究材料集合不得被写稿选材缩减"
    assert len(refs["note_ids"]) == 20
    assert len(refs["notes"]) == 20, "材料元信息必须完整"
    assert refs["run_id"] == rid
    assert refs["run_ids"] == [rid]

    # 只有对应 5 篇 selected_for_writing=True
    flags = {
        n["note_id"]: bool(n.get("selected_for_writing"))
        for n in refs["notes"]
    }
    assert [nid for nid, v in flags.items() if v] == selected


def test_session_material_refs_before_after_handoff_unchanged(session_root):
    """创建 Handoff 前后，material_refs 的研究侧字段完全一致。"""
    rid, note_ids = _make_run_with_notes(20)
    selected = note_ids[:5]
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=selected, run_id=rid, session_id=sid
    )

    before = session_store.load_session(sid)["material_refs"]
    handoff_store.create_handoff_from_session(sid)
    after = session_store.load_session(sid)["material_refs"]

    assert before["note_ids"] == after["note_ids"]
    assert before["run_id"] == after["run_id"]
    assert before["run_ids"] == after["run_ids"]
    assert len(before["notes"]) == len(after["notes"])


def test_handoff_does_not_shrink_note_ids_when_only_one_selected(session_root):
    """极端情形：只选 1 篇，研究集合也不得缩成 1。"""
    rid, note_ids = _make_run_with_notes(20)
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=[note_ids[0]], run_id=rid, session_id=sid
    )

    handoff = handoff_store.create_handoff_from_session(sid)
    assert handoff["evidence_refs"]["note_ids"] == [note_ids[0]]

    refs = session_store.load_session(sid)["material_refs"]
    assert len(refs["note_ids"]) == 20


# ── 测试 2：指纹 / freshness / 版本不变 ───────────────────────────────────


def test_freshness_and_fingerprint_survive_handoff(session_root):
    """创建 Handoff 前后：研究指纹不变、freshness 仍 fresh、版本与选择不变。"""
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )

    rid, note_ids = _make_run_with_notes(20)
    selected = note_ids[:5]
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=selected, run_id=rid, session_id=sid
    )

    # 模拟一次已完成的研究（写入指纹与结果版本）
    fp_before = compute_current_input_fingerprint(session_store.load_session(sid))
    session_store.patch_session(
        sid,
        {
            "research_topics": {
                "summary": "总结",
                "findings": [],
                "scope": {},
                "limitations": [],
                "degraded": [],
            },
            "research_topics_input_fingerprint": fp_before,
            "research_topics_result_version": "VER-001",
        },
    )

    handoff_store.create_handoff_from_session(sid)

    after = session_store.load_session(sid)
    fp_after = compute_current_input_fingerprint(after)
    assert fp_after == fp_before, "创建 Handoff 不得改变研究输入指纹"

    assert after["research_topics_input_fingerprint"] == fp_before
    assert after["research_topics_result_version"] == "VER-001"

    # freshness 判定仍为 fresh
    from app.services.research.research_read_service import _compute_freshness

    assert _compute_freshness(after, fp_after) == "fresh"


def test_accepted_finding_and_version_survive_handoff(session_root):
    """accepted Finding 与 result_version 在创建 Handoff 后不变。"""
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )

    rid, note_ids = _make_run_with_notes(20)
    selected = note_ids[:5]
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=selected, run_id=rid, session_id=sid
    )
    fp = compute_current_input_fingerprint(session_store.load_session(sid))
    session_store.patch_session(
        sid,
        {
            "research_topics": {
                "summary": "",
                "findings": [
                    {"finding_id": "rf_01", "finding": "结论", "title": "标题"}
                ],
                "scope": {},
                "limitations": [],
                "degraded": [],
            },
            "research_topics_input_fingerprint": fp,
            "research_topics_result_version": "VER-1",
            "research_findings_selection": {
                "input_fingerprint": fp,
                "result_version": "VER-1",
                "selections": [
                    {"finding_id": "rf_01", "status": "accepted", "note": ""}
                ],
                "updated_at": "2026-01-01T00:00:00+00:00",
            },
        },
    )

    handoff_store.create_handoff_from_session(sid)

    after = session_store.load_session(sid)
    assert after["research_topics_result_version"] == "VER-1"
    sel = after.get("research_findings_selection") or {}
    assert sel.get("result_version") == "VER-1"
    assert [s["finding_id"] for s in sel.get("selections") or []] == ["rf_01"]
    assert sel["selections"][0]["status"] == "accepted"


# ── 测试 3：连续创建两次 Handoff ─────────────────────────────────────────


def test_two_consecutive_handoffs_both_succeed(session_root):
    """同一 Session 连续建两次 Handoff：两次成功，证据包各 5 篇，集合恒 20。"""
    rid, note_ids = _make_run_with_notes(20)
    selected = note_ids[:5]
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=selected, run_id=rid, session_id=sid
    )

    h1 = handoff_store.create_handoff_from_session(sid)
    h2 = handoff_store.create_handoff_from_session(sid)

    assert h1["handoff_id"] != h2["handoff_id"]
    for h in (h1, h2):
        assert h["evidence_resolve_ok"] is True
        assert h["evidence_item_count"] == 5
        assert h["evidence_refs"]["note_ids"] == selected

    refs = session_store.load_session(sid)["material_refs"]
    assert len(refs["note_ids"]) == 20
    assert len(refs["notes"]) == 20
    flags = [n for n in refs["notes"] if n.get("selected_for_writing")]
    assert len(flags) == 5


def test_two_handoffs_keep_freshness(session_root):
    """连续两次创建 Handoff 后 freshness 仍为 fresh（旧实现第二次必 stale）。"""
    from app.services.research.research_read_service import _compute_freshness
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )

    rid, note_ids = _make_run_with_notes(20)
    selected = note_ids[:5]
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=selected, run_id=rid, session_id=sid
    )
    fp = compute_current_input_fingerprint(session_store.load_session(sid))
    session_store.patch_session(
        sid,
        {
            "research_topics": {"summary": "", "findings": [], "scope": {}},
            "research_topics_input_fingerprint": fp,
            "research_topics_result_version": "V1",
        },
    )

    handoff_store.create_handoff_from_session(sid)
    mid = session_store.load_session(sid)
    assert _compute_freshness(mid, fp) == "fresh"

    handoff_store.create_handoff_from_session(sid)
    end = session_store.load_session(sid)
    assert _compute_freshness(end, fp) == "fresh"
    assert compute_current_input_fingerprint(end) == fp


# ── 测试 4：apply_kept_notes_to_refs 加固（方案 C）────────────────────────


@pytest.mark.parametrize(
    "note_ids_key",
    [None, [], ["aaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbb"]],
)
def test_apply_kept_never_replaces_research_note_ids(note_ids_key):
    """refs 缺 note_ids / 显式空 / 原有非空 —— 三种情况都不替换研究集合。"""
    kept = ["cccccccccccccccccccccccc"]
    refs = {
        "run_id": "R1",
        "run_ids": ["R1"],
        "notes": [
            {
                "note_id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "crawl_phase": "exploratory",
                "selected_for_writing": False,
                "run_id": "R1",
            },
            {
                "note_id": "bbbbbbbbbbbbbbbbbbbbbbbb",
                "crawl_phase": "targeted",
                "selected_for_writing": True,
                "run_id": "R1",
            },
        ],
    }
    if note_ids_key is not None:
        refs["note_ids"] = list(note_ids_key)

    out = material_chat_service.apply_kept_notes_to_refs(refs, kept)

    # 研究集合：缺则仍缺；有则原样保留
    if note_ids_key is None:
        assert "note_ids" not in out, "不得凭空创建 note_ids"
    else:
        assert out["note_ids"] == list(note_ids_key), "不得覆盖研究集合"

    assert out["run_id"] == "R1"
    assert out["run_ids"] == ["R1"]

    # kept 被标记为选中
    flags = {n["note_id"]: n.get("selected_for_writing") for n in out["notes"]}
    assert flags["cccccccccccccccccccccccc"] is True
    assert flags["aaaaaaaaaaaaaaaaaaaaaaaa"] is False
    # 原本已选中的保持选中
    assert flags["bbbbbbbbbbbbbbbbbbbbbbbb"] is True


def test_apply_kept_does_not_mutate_input():
    """入参不被原地修改。"""
    refs = {
        "run_id": "R1",
        "notes": [
            {"note_id": "aaaaaaaaaaaaaaaaaaaaaaaa", "selected_for_writing": False}
        ],
    }
    before = json.dumps(refs, sort_keys=True)
    material_chat_service.apply_kept_notes_to_refs(
        refs, ["aaaaaaaaaaaaaaaaaaaaaaaa"]
    )
    assert json.dumps(refs, sort_keys=True) == before


def test_apply_kept_keeps_existing_metadata():
    """crawl_phase / run_id 等既有元信息不被破坏。"""
    refs = {
        "note_ids": ["aaaaaaaaaaaaaaaaaaaaaaaa"],
        "notes": [
            {
                "note_id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                "crawl_phase": "targeted",
                "selected_for_writing": False,
                "run_id": "RUN-X",
            }
        ],
    }
    out = material_chat_service.apply_kept_notes_to_refs(
        refs, ["aaaaaaaaaaaaaaaaaaaaaaaa"]
    )
    meta = out["notes"][0]
    assert meta["crawl_phase"] == "targeted"
    assert meta["run_id"] == "RUN-X"
    assert meta["selected_for_writing"] is True


def test_apply_kept_adds_missing_kept_entry_without_touching_note_ids():
    """kept 里有 refs 未收录的条目 → 补 notes 元信息，但不补进 note_ids。"""
    refs = {
        "note_ids": ["aaaaaaaaaaaaaaaaaaaaaaaa"],
        "notes": [
            {"note_id": "aaaaaaaaaaaaaaaaaaaaaaaa", "selected_for_writing": False}
        ],
    }
    out = material_chat_service.apply_kept_notes_to_refs(
        refs, ["zzzzzzzzzzzzzzzzzzzzzzzz"]
    )
    assert out["note_ids"] == ["aaaaaaaaaaaaaaaaaaaaaaaa"]
    ids = [n["note_id"] for n in out["notes"]]
    assert "zzzzzzzzzzzzzzzzzzzzzzzz" in ids
    kept_meta = [n for n in out["notes"] if n["note_id"] == "zzzzzzzzzzzzzzzzzzzzzzzz"][0]
    assert kept_meta["selected_for_writing"] is True


# ── 测试 5：回归 S7（research_findings_snapshot 正常交接）────────────────


def test_s7_snapshot_still_handed_off(session_root):
    """回归：accepted 发现仍正常进入 Handoff 快照，且与机会快照并存。"""
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )
    rid, note_ids = _make_run_with_notes(20)
    selected = note_ids[:5]
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    _make_session_with_materials(
        note_ids, selected=selected, run_id=rid, session_id=sid
    )
    fp = compute_current_input_fingerprint(session_store.load_session(sid))
    session_store.patch_session(
        sid,
        {
            "research_topics": {
                "summary": "总结",
                "findings": [
                    {
                        "finding_id": "rf_01",
                        "finding": "结论内容",
                        "title": "标题",
                        "kind": "observation",
                        "evidence_strength": "medium",
                        "supporting_evidence": [],
                        "counter_evidence": [],
                    }
                ],
                "scope": {},
            },
            "research_topics_input_fingerprint": fp,
            "research_topics_result_version": "VER-1",
            "research_findings_selection": {
                "input_fingerprint": fp,
                "result_version": "VER-1",
                "selections": [
                    {"finding_id": "rf_01", "status": "accepted", "note": ""}
                ],
                "updated_at": "2026-01-01T00:00:00+00:00",
            },
        },
    )

    handoff = handoff_store.create_handoff_from_session(sid)

    snap = handoff.get("research_findings_snapshot")
    assert snap is not None, "accepted 发现必须进入快照"
    assert [f["finding_id"] for f in snap["findings"]] == ["rf_01"]
    assert snap["result_version"] == "VER-1"
    assert snap["input_fingerprint"] == fp
    # 与机会快照并存（互不覆盖）
    assert "selected_opportunity" in handoff


def test_merge_selected_flags_helper_preserves_research_set():
    """辅助函数：只改标记，不改研究集合。"""
    refs = {
        "run_id": "R1",
        "run_ids": ["R1"],
        "note_ids": ["a" * 24, "b" * 24],
        "notes": [
            {"note_id": "a" * 24, "selected_for_writing": False, "crawl_phase": "exploratory"},
            {"note_id": "b" * 24, "selected_for_writing": True, "crawl_phase": "targeted"},
        ],
    }
    out = handoff_store.merge_selected_flags_into_refs(refs, ["a" * 24])
    assert out["note_ids"] == ["a" * 24, "b" * 24]
    assert out["run_id"] == "R1"
    assert out["run_ids"] == ["R1"]
    flags = {n["note_id"]: n["selected_for_writing"] for n in out["notes"]}
    assert flags["a" * 24] is True
    assert flags["b" * 24] is False, "不在写稿集合的必须被置为 False"
    # 元信息保留
    metas = {n["note_id"]: n for n in out["notes"]}
    assert metas["b" * 24]["crawl_phase"] == "targeted"


def test_merge_selected_flags_does_not_mutate_input():
    """辅助函数不原地修改入参。"""
    refs = {
        "note_ids": ["a" * 24],
        "notes": [{"note_id": "a" * 24, "selected_for_writing": False}],
    }
    before = json.dumps(refs, sort_keys=True)
    handoff_store.merge_selected_flags_into_refs(refs, ["a" * 24])
    assert json.dumps(refs, sort_keys=True) == before
