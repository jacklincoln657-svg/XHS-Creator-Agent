# -*- coding: utf-8 -*-
"""阶段三（写稿交接层防超限）定向测试。

## 覆盖三条

| # | 阶段三条目 | 测试 |
|---|---|---|
| ① | **后端选材硬闸** —— 勾选数 > 20 ⇒ 报错 + Session 零写入 | T-1 ~ T-3 |
| ② | **写稿交接拦截** —— 交接材料数 > 20 ⇒ 拒绝（不写盘、不推进 stage） | T-4 ~ T-5 |
| ③ | **`merge_material_refs` 不覆盖用户取消** —— 用户主动取消的素材不被重新勾上 | T-6 ~ T-9 |

## 关键不变量

- 超限时 **Session 零写入**（连 `updated_at` 都不变）
- **不静默截断** —— 一律抛错，让用户自己取消部分
- 旧数据兼容：从未标记过的会话仍走「回退全量 note_ids」
"""

from __future__ import annotations

import pytest

from app.services.research import handoff_store, session_store
from app.services.research.handoff_store import (
    create_handoff_from_session,
    merge_material_refs,
    writing_note_ids_from_refs,
)
from app.services.research.material_limits import MAX_WRITING_MATERIALS
from app.services.research.material_selection_service import (
    ERR_TOO_MANY_SELECTED,
    MaterialSelectionError,
    update_material_selection,
)
from app.services.research.research_authorization import build_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research.run_store import (
    create_run_record,
    new_run_id,
    save_result,
)


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def session_root(tmp_path, monkeypatch):
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)
    return {"sessions": sdir, "handoffs": hdir, "runs": rdir, "notes": ndir}


def _ready_brief() -> dict:
    return {
        "status": "ready",
        "subject": "主题",
        "domain": "域",
        "task_goal": "任务目标",
        "content_angle": "",
        "search_keywords": ["k1"],
    }


def _make_run_with_notes(n: int) -> tuple[str, list[str]]:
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


def _make_session(
    note_ids: list[str],
    *,
    selected: list[str],
    run_id: str,
) -> str:
    """建一个**过了全部门禁**的会话（能一路走到 handoff 校验点）。"""
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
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
    task_id = "task_stage3"
    direction = "真实吐槽角度"
    rec = session_store.load_session(sid)
    rec["research_task_id"] = task_id
    rec["research_authorization"] = build_authorization(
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
    return sid


def _flags(sid: str) -> dict[str, bool]:
    refs = session_store.load_session(sid)["material_refs"]
    return {
        n["note_id"]: bool(n.get("selected_for_writing"))
        for n in refs.get("notes") or []
    }


# ── ① 后端选材硬闸 ─────────────────────────────────────────────────────────


def test_selection_allows_exactly_at_limit(session_root):
    """T-1：恰好 20 篇（= 上限）⇒ 允许。"""
    rid, note_ids = _make_run_with_notes(25)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    result = update_material_selection(sid, note_ids[:MAX_WRITING_MATERIALS])

    assert result["selected_count"] == MAX_WRITING_MATERIALS
    assert len(result["selected_note_ids"]) == MAX_WRITING_MATERIALS


def test_selection_rejects_over_limit_with_zero_write(session_root):
    """T-2：超上限 ⇒ 报错 `too_many_selected`，且 Session **零写入**。"""
    rid, note_ids = _make_run_with_notes(25)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    before = session_store.load_session(sid)
    before_flags = _flags(sid)
    before_updated = before.get("updated_at")

    with pytest.raises(MaterialSelectionError) as exc:
        update_material_selection(sid, note_ids[:MAX_WRITING_MATERIALS + 1])

    assert exc.value.code == ERR_TOO_MANY_SELECTED
    assert exc.value.detail == ERR_TOO_MANY_SELECTED
    assert exc.value.limit == MAX_WRITING_MATERIALS
    assert exc.value.requested_count == MAX_WRITING_MATERIALS + 1

    after = session_store.load_session(sid)
    assert _flags(sid) == before_flags, "超限时不得改任何选材标记"
    assert after.get("updated_at") == before_updated, "超限时不得更新 Session"
    assert after["material_refs"]["note_ids"] == note_ids


def test_selection_error_code_is_stable(session_root):
    """T-3：错误码是**业务码**（前端按它分支），不是 HTTP 状态码。"""
    rid, note_ids = _make_run_with_notes(25)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    with pytest.raises(MaterialSelectionError) as exc:
        update_material_selection(sid, note_ids[:MAX_WRITING_MATERIALS + 3])

    assert exc.value.code == "too_many_selected"
    assert exc.value.detail == "too_many_selected"
    # 人类可读说明（不参与机器判断）
    assert str(MAX_WRITING_MATERIALS) in exc.value.message


# ── ② 写稿交接拦截 ─────────────────────────────────────────────────────────


def test_handoff_rejects_over_limit(session_root):
    """T-4：已选 > 20 篇 ⇒ 拒绝创建 Handoff，且**不写盘**。"""
    rid, note_ids = _make_run_with_notes(25)
    sid = _make_session(
        note_ids,
        selected=note_ids[:MAX_WRITING_MATERIALS + 2],
        run_id=rid,
    )

    with pytest.raises(ValueError) as exc:
        create_handoff_from_session(sid)

    assert str(exc.value) == "too_many_materials"
    # ⚠️ 不留半成品 Handoff
    assert list((session_root["handoffs"]).glob("*.json")) == []


def test_handoff_allows_at_limit(session_root):
    """T-5：恰好 20 篇 ⇒ 正常创建 Handoff。"""
    rid, note_ids = _make_run_with_notes(25)
    sid = _make_session(note_ids, selected=note_ids[:MAX_WRITING_MATERIALS], run_id=rid)

    rec = create_handoff_from_session(sid)

    assert rec["handoff_id"]
    assert len(rec["evidence_refs"]["note_ids"]) == MAX_WRITING_MATERIALS


# ── ③ merge_material_refs 不覆盖用户取消 ──────────────────────────────────


def test_merge_keeps_user_cancelled_note_unselected():
    """T-6：⭐ 核心缺陷 —— 用户在**定向轮**主动取消的素材，下一轮**不被重新勾上**。

    ⚠️ 判据口径：「定向轮 + `False`」是**可证明**的用户取消
    （系统对定向轮只写 `True`）⇒ 保留 `False`。
    """
    old = {
        "run_id": "r1",
        "run_ids": ["r1"],
        "note_ids": ["a", "b"],
        "notes": [
            {
                "note_id": "a",
                "crawl_phase": "exploratory",
                "selected_for_writing": True,
                "run_id": "r1",
            },
            {
                # ⚠️ 用户在**定向轮**主动取消了这一篇
                "note_id": "b",
                "crawl_phase": "targeted",
                "selected_for_writing": False,
                "run_id": "r1",
            },
        ],
    }
    new = {
        "run_id": "r2",
        "run_ids": ["r2"],
        "note_ids": ["b", "c"],
        "notes": [
            {
                "note_id": "b",
                "crawl_phase": "targeted",
                "selected_for_writing": True,  # 本轮默认会勾上
                "run_id": "r2",
            },
            {
                "note_id": "c",
                "crawl_phase": "targeted",
                "selected_for_writing": True,
                "run_id": "r2",
            },
        ],
    }

    merged = merge_material_refs(old, new, crawl_phase="targeted")

    by_id = {n["note_id"]: n for n in merged["notes"]}
    assert by_id["b"]["selected_for_writing"] is False, "用户主动取消必须被尊重"
    assert by_id["c"]["selected_for_writing"] is True, "本轮新笔记默认入选（行为不变）"
    assert writing_note_ids_from_refs(merged) == ["a", "c"]


def test_merge_exploratory_false_uses_current_default():
    """T-6b：⭐ **不回归** —— 摸底轮的 `False`（系统默认）仍按本轮默认值处理。

    ⚠️ 摸底轮的 `False` **有歧义**（可能是系统默认，也可能是用户取消），
    ⇒ 判据无法证明 ⇒ 沿用本轮默认值（保持旧行为）。
    ⚠️ 若这里错误地保留 `False`，定向轮会**丢失**摸底轮的素材。
    """
    old = {
        "run_id": "r1",
        "run_ids": ["r1"],
        "note_ids": ["x"],
        "notes": [
            {
                "note_id": "x",
                "crawl_phase": "exploratory",
                "selected_for_writing": False,
                "run_id": "r1",
            }
        ],
    }
    new = {
        "run_id": "r2",
        "run_ids": ["r2"],
        "note_ids": ["x"],
        "notes": [
            {
                "note_id": "x",
                "crawl_phase": "targeted",
                "selected_for_writing": True,
                "run_id": "r2",
            }
        ],
    }

    merged = merge_material_refs(old, new, crawl_phase="targeted")

    by_id = {n["note_id"]: n for n in merged["notes"]}
    assert by_id["x"]["selected_for_writing"] is True, "摸底轮素材不能丢"


def test_merge_keeps_user_selected_note_selected():
    """T-7：用户已勾选的素材不被本轮默认值改成未选。"""
    old = {
        "run_id": "r1",
        "run_ids": ["r1"],
        "note_ids": ["a"],
        "notes": [
            {
                "note_id": "a",
                "crawl_phase": "exploratory",
                "selected_for_writing": True,
                "run_id": "r1",
            }
        ],
    }
    new = {
        "run_id": "r2",
        "run_ids": ["r2"],
        "note_ids": ["a"],
        "notes": [
            {
                "note_id": "a",
                "crawl_phase": "exploratory",
                "selected_for_writing": False,
                "run_id": "r2",
            }
        ],
    }

    merged = merge_material_refs(old, new, crawl_phase="exploratory")

    by_id = {n["note_id"]: n for n in merged["notes"]}
    assert by_id["a"]["selected_for_writing"] is True


def test_merge_legacy_note_without_flag_uses_current_default():
    """T-8：旧会话（从未标记过）⇒ 仍按本轮默认值（**旧行为不变**）。"""
    old = {
        "run_id": "r1",
        "run_ids": ["r1"],
        "note_ids": ["a"],
        "notes": [
            {
                "note_id": "a",
                "crawl_phase": "exploratory",
                # ⚠️ 键存在但值为空 = 「未设置」
                "selected_for_writing": None,
                "run_id": "r1",
            }
        ],
    }
    new = {
        "run_id": "r2",
        "run_ids": ["r2"],
        "note_ids": ["a"],
        "notes": [
            {
                "note_id": "a",
                "crawl_phase": "targeted",
                "selected_for_writing": True,
                "run_id": "r2",
            }
        ],
    }

    merged = merge_material_refs(old, new, crawl_phase="targeted")

    by_id = {n["note_id"]: n for n in merged["notes"]}
    assert by_id["a"]["selected_for_writing"] is True, "未设置 ⇒ 沿用本轮默认"


def test_merge_new_note_only_gets_default():
    """T-9：本轮全新笔记 ⇒ 按本轮 phase 取默认（定向=入选 / 摸底=未入选）。"""
    old = {
        "run_id": "r1",
        "run_ids": ["r1"],
        "note_ids": [],
        "notes": [],
    }
    new = {
        "run_id": "r2",
        "run_ids": ["r2"],
        "note_ids": ["x"],
        "notes": [
            {
                "note_id": "x",
                "crawl_phase": "targeted",
                "selected_for_writing": True,
                "run_id": "r2",
            }
        ],
    }

    merged = merge_material_refs(old, new, crawl_phase="targeted")

    by_id = {n["note_id"]: n for n in merged["notes"]}
    assert by_id["x"]["selected_for_writing"] is True
