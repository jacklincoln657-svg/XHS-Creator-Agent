"""A+B 工作包 B：材料选择接口（`PATCH .../material-selection`）单元测试。

## 覆盖 GPT-6 批准的接口约束

| 约束 | 测试 |
|---|---|
| ① 锁内读 → 锁内校验 → 锁内构造 → 锁内原子写 | B-1 ~ B-9 |
| ② 提交的 ID 必须属于当前 `material_refs.note_ids` | B-4 / B-5 |
| ③ 只更新 `notes[].selected_for_writing`，保留 `note_ids`/`run_ids`/`run_id` | B-1 ~ B-3 |
| ④ 非法 ID **零写入**（连消息、更新时间都不留） | B-4 |

## 关键不变量（GPT-6 补充 B/C 的固化）

- 选材切换**不改变**研究材料集合 / 指纹 / freshness / result_version / accepted Finding / 快照
- 语义是「**设置**」而非「追加」⇒ 能取消勾选
- `selected_note_ids=[]` 合法（全部取消）
"""

from __future__ import annotations

import pytest

from app.services.research import handoff_store, session_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research.material_selection_service import (
    MaterialSelectionError,
    update_material_selection,
)
from app.services.research.research_topics_service import (
    compute_current_input_fingerprint,
)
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


def _make_run_with_notes(n: int = 20) -> tuple[str, list[str]]:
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
    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # ⚠️ 本文件测的是「**选材**」这一环（`no_material_selected`），
    #    但**必须先过承诺门禁与写稿就绪门禁**才能走到那个检查点。
    # ⚠️ 用**生产代码的构造器**，避免手写字段名与真实结构漂移。
    task_id = "task_test_mat_selection"
    direction = "真实吐槽角度"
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


# ── B-1：正常设置选中集 ────────────────────────────────────────────────────


def test_set_selection_keeps_research_material_intact(session_root):
    """约束 ③：只改 selected_for_writing；note_ids / run_ids / run_id 原样保留。"""
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    result = update_material_selection(sid, note_ids[:3])

    assert result["selected_count"] == 3
    assert result["total_count"] == 20
    assert result["selected_note_ids"] == note_ids[:3]

    refs = session_store.load_session(sid)["material_refs"]
    assert refs["note_ids"] == note_ids, "研究材料集合不得改变"
    assert refs["run_id"] == rid
    assert refs["run_ids"] == [rid]
    assert len(refs["notes"]) == 20, "材料元信息必须完整"


# ── B-2：取消勾选是「设置」语义而非「追加」 ────────────────────────────────


def test_unchecking_works_set_semantics(session_root):
    """⚠️ 关键：`apply_kept_notes_to_refs` 是「追加」语义；本接口必须能取消。"""
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    update_material_selection(sid, note_ids[:3])

    flags = _flags(sid)
    assert sum(flags.values()) == 3, "5 → 3 必须真的取消掉 2 篇"
    assert flags[note_ids[3]] is False
    assert flags[note_ids[4]] is False


# ── B-3：全部取消勾选合法 ──────────────────────────────────────────────────


def test_empty_selection_is_allowed(session_root):
    """`selected_note_ids=[]` 是合法状态，不报错。"""
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    result = update_material_selection(sid, [])

    assert result["selected_count"] == 0
    assert result["total_count"] == 20
    assert result["selected_note_ids"] == []

    refs = session_store.load_session(sid)["material_refs"]
    assert refs["note_ids"] == note_ids, "取消全部不得清空研究材料集合"
    assert not any(_flags(sid).values())


# ── B-4：非法 ID ⇒ 零写入 ──────────────────────────────────────────────────


def test_unknown_note_id_rejected_with_zero_side_effects(session_root):
    """约束 ② + ④：非法 ID ⇒ 拒绝，且 Session 完全未被修改。"""
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    before = session_store.load_session(sid)
    before_updated_at = before.get("updated_at")
    before_msgs = len(before.get("messages") or [])

    with pytest.raises(MaterialSelectionError) as exc:
        update_material_selection(sid, note_ids[:3] + ["ffffffffffffffffffffffff"])

    assert exc.value.detail == "unknown_note_id"

    after = session_store.load_session(sid)
    assert after.get("updated_at") == before_updated_at, "非法 ID 不得更新时间戳"
    assert len(after.get("messages") or []) == before_msgs, "非法 ID 不得留消息"
    assert after["material_refs"] == before["material_refs"], "非法 ID 零写入"


# ── B-5：历史 Finding 证据来源（不在 note_ids 内）不得借选择操作进入 ────────


def test_note_outside_research_set_cannot_be_selected(session_root):
    """约束 ② 核心用例：不在 `note_ids` 内的 ID 一律拒绝。

    这条对应 GPT-6 的明确要求：
    「不能因为某个 ID 出现在历史 Finding 证据来源中，
      就允许它借材料选择操作进入当前研究材料集合。」
    """
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    outsider = "a" * 24  # 形似 note_id，但不属于研究材料集合

    with pytest.raises(MaterialSelectionError) as exc:
        update_material_selection(sid, [outsider])

    assert exc.value.detail == "unknown_note_id"

    refs = session_store.load_session(sid)["material_refs"]
    assert outsider not in refs["note_ids"]
    assert len(refs["notes"]) == 20


# ── B-6 / B-7：指纹 / freshness / result_version 不变 ───────────────────────


def test_fingerprint_and_result_version_unchanged_across_switches(session_root):
    """GPT-6 补充 C：选材切换不改变研究身份。"""
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    # 造一个研究结果（含版本与指纹），模拟 S7/S8 场景
    fp0 = compute_current_input_fingerprint(session_store.load_session(sid))
    session_store.patch_session(
        sid,
        {
            "research_topics_result_version": "v-test-1",
            "research_topics_input_fingerprint": fp0,
        },
    )

    for target in (
        note_ids[:5],
        note_ids[:3],
        [],
        note_ids[:5],
    ):
        update_material_selection(sid, target)
        sess = session_store.load_session(sid)
        assert compute_current_input_fingerprint(sess) == fp0, (
            f"选材切换到 {len(target)} 篇后指纹变了"
        )
        assert sess["research_topics_result_version"] == "v-test-1", (
            "选材切换不得改变 result_version"
        )
        assert sess["material_refs"]["note_ids"] == note_ids


# ── B-8：accepted Finding 与快照不因选材而变 ───────────────────────────────


def test_accepted_findings_snapshot_survives_selection_change(session_root):
    """GPT-6 补充 B：勾选材料不得过滤掉已确认 Finding 的证据（含反例）。"""
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    # 造一条带反例的 finding，并标记 accepted
    # ⚠️ 版本与指纹必须设在 **session 级**（`research_topics_result_version` /
    #    `research_topics_input_fingerprint`），否则选择记录校验不通过。
    fp_now = compute_current_input_fingerprint(session_store.load_session(sid))
    session_store.patch_session(
        sid,
        {
            "research_topics_result_version": "v-test-1",
            "research_topics_input_fingerprint": fp_now,
            "research_topics": {
                "summary": "摘要",
                "findings": [
                    {
                        "finding_id": "rf_01",
                        "title": "标题",
                        "finding": "结论",
                        "why": "依据",
                        "limits": "局限",
                        "confidence_text": "证据有限（存在反例）",
                        "note_count": 3,
                        "evidence_count": 4,
                        "supporting_evidence": [
                            {
                                "note_id": note_ids[0],
                                "kind": "body",
                                "locator": "L1",
                                "excerpt": "支持摘录A",
                            },
                            {
                                "note_id": note_ids[1],
                                "kind": "comment",
                                "locator": "L2",
                                "excerpt": "支持摘录B",
                            },
                        ],
                        "counter_evidence": [
                            {
                                "note_id": note_ids[19],
                                "kind": "body",
                                "locator": "L3",
                                "excerpt": "反例摘录C",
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
                "result_version": "v-test-1",
                "input_fingerprint": fp_now,
                "selections": [{"finding_id": "rf_01", "status": "accepted"}],
            },
        },
    )

    def _snapshot():
        snap = handoff_store.build_research_findings_snapshot(
            session_store.load_session(sid)
        )
        assert snap is not None, "accepted Finding 必须能产出快照"
        return snap

    snap_before = _snapshot()
    assert len(snap_before["findings"][0]["counter_evidence"]) == 1, "前置：反例存在"

    # 只勾选支持证据里的 1 篇（不含反例那篇）
    update_material_selection(sid, [note_ids[0]])

    snap_after = _snapshot()
    assert snap_after == snap_before, "选材不得改变 Finding 快照（含反例）"
    assert len(snap_after["findings"][0]["counter_evidence"]) == 1, (
        "反例不得因用户只勾选部分支持材料而丢失"
    )


# ── B-9：并发安全（无丢失更新） ────────────────────────────────────────────


def test_concurrent_selection_updates_are_serialized(session_root):
    """`update_session_if` 的锁保证原子写；并发下不得产生丢失更新或非法状态。"""
    import threading

    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    errors: list[BaseException] = []

    def _worker(target: list[str]) -> None:
        try:
            update_material_selection(sid, target)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=(note_ids[: 5 + i],))
        for i in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发更新不应抛错：{errors}"

    refs = session_store.load_session(sid)["material_refs"]
    assert refs["note_ids"] == note_ids, "并发不得改动研究材料集合"
    flags = _flags(sid)
    # 最终状态必须是某一次合法提交的结果（选中集合连续、无矛盾）
    selected = [nid for nid in note_ids if flags.get(nid)]
    assert len(selected) in (5, 6, 7, 8, 9)


# ── Handoff 侧：空选材 ⇒ 拒绝创建（GPT-6 批准） ─────────────────────────────


def test_handoff_rejected_when_no_material_selected(session_root):
    """用户取消全部勾选 ⇒ Handoff **被真正阻止**（不分配 ID、不写盘、不推进 stage）。"""
    rid, note_ids = _make_run_with_notes(20)
    sid = _make_session(note_ids, selected=note_ids[:5], run_id=rid)

    update_material_selection(sid, [])  # 全部取消

    before = session_store.load_session(sid)
    handoffs_before = len(list((session_root["handoffs"]).glob("*.json")))

    with pytest.raises(ValueError) as exc:
        handoff_store.create_handoff_from_session(sid)

    assert "no_material_selected" in str(exc.value)

    # 未写盘
    handoffs_after = len(list((session_root["handoffs"]).glob("*.json")))
    assert handoffs_after == handoffs_before, "被拒绝时不得写 Handoff 文件"

    # 未推进 stage
    after = session_store.load_session(sid)
    assert after.get("stage") == before.get("stage"), "被拒绝时不得推进 stage"


def test_handoff_without_notes_meta_falls_back_to_full_material_set(session_root):
    """⚠️ 边界：无 `notes` 元信息时**无法**区分「取消全部」与「元信息缺失」。

    `writing_note_ids_from_refs` 在无 notes 时**回退全量 note_ids**（既有设计），
    ⇒ 此时不触发 `no_material_selected`，按全量材料创建 Handoff。

    本测试把这个边界**固化**，避免未来误改。
    """
    rid, note_ids = _make_run_with_notes(20)
    sess = session_store.create_session(user_goal_raw="目标")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": _ready_brief(),
            "stage": "materials_ready",
            "append_run_id": rid,
            "material_refs": {
                "run_id": rid,
                "run_ids": [rid],
                "note_ids": list(note_ids),
                "notes": [],
            },
        },
    )
    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # ⚠️ 本测试测的是「无 notes 元信息 ⇒ 回退全量」这一环，
    #    但**必须先过承诺门禁与写稿就绪门禁**才能走到那个检查点。
    task_id = "task_test_mat_selection_fallback"
    direction = "真实吐槽角度"
    rec = session_store.load_session(sid)
    rec["research_task_id"] = task_id
    rec["research_authorization"] = research_authorization.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=rid,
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

    handoff = handoff_store.create_handoff_from_session(sid)
    assert handoff["evidence_refs"]["note_ids"] == note_ids
    assert handoff["evidence_resolve_ok"] is True
