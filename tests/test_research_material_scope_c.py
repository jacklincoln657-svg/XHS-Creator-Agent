"""C 阶段：研究材料集合口径修正的定向测试。

## 背景（C 审计裁定）

`progress.note_ids`（**抓取轨迹全集**）被错误地提升为**最终入选材料**，
导致研究实际输入 19 篇，而最终入选只有 18 篇 —— 前端展示与研究输入不一致。

## 裁定要点

| 裁定 | 落地 |
|---|---|
| Q1 研究只用最终入选材料 | `build_refs_from_run_result` 只从 `result.items` 派生 `note_ids` |
| Q2 材料索引 == 研究输入 | `list_note_index` 用严格口径 `_current_material_note_ids` |
| Q3 允许无来源 Run 的 NoteBundle 引用 | `resolve_evidence_items` 的 NoteBundle 直引用分支**不得**被误杀 |
| Q5 抓取但未入选不展示 | 未入选的轨迹 id 不进材料集合 ⇒ 不进索引 |
| **禁止 fallback** | `result.items` 为空时**不得**回退 `progress.note_ids` |

运行：pytest tests/test_research_material_scope_c.py -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    """把四类存储指向临时目录：sessions / runs / notes / handoffs。"""
    from app.services.research import handoff_store, session_store

    sdir = tmp_path / "research_sessions"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    hdir = tmp_path / "creation_handoffs"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)
    ndir.mkdir(parents=True, exist_ok=True)
    return {"sessions": sdir, "runs": rdir, "notes": ndir, "handoffs": hdir}


def _write_run(
    roots: Dict[str, Path],
    run_id: str,
    *,
    items: Optional[List[Dict[str, Any]]] = None,
    progress_note_ids: Optional[List[str]] = None,
    write_result: bool = True,
    status: str = "succeeded",
) -> Path:
    """写一个 run 目录（`status.json` + 可选 `result.json`）。"""
    d = roots["runs"] / run_id
    d.mkdir(parents=True, exist_ok=True)
    rec: Dict[str, Any] = {"run_id": run_id, "status": status}
    if progress_note_ids is not None:
        rec["progress"] = {"note_ids": list(progress_note_ids)}
    (d / "status.json").write_text(
        json.dumps(rec, ensure_ascii=False), encoding="utf-8"
    )
    if write_result:
        payload: Dict[str, Any] = {
            "run_id": run_id,
            "status": status,
            "count": len(items or []),
            "items": list(items or []),
        }
        (d / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    return d


def _item(note_id: str, title: str = "标题") -> Dict[str, Any]:
    """构造一条带 URL 的 item（能被 `stable_item_id` 解析出真实 id）。"""
    return {
        "title": title,
        "content": "正文",
        "url": f"https://www.xiaohongshu.com/search_result/{note_id}?xsec_token=abc",
        "likes": 10,
        "favorites": 5,
        "comments": 3,
        "tags": [],
        "author": "作者",
        "publish_time": "2026-01-01",
        "keyword_used": "关键词",
    }


# ── T1：result.items 2 条 / progress 3 条 → 材料只有 2 条 ─────────────────


def test_t1_progress_ids_not_promoted_to_materials(roots):
    """T1：抓取轨迹里的额外 id **不得**成为研究材料。"""
    from app.services.research import handoff_store

    _write_run(
        roots,
        "runt1xxxx",
        items=[_item("aaaaaaaaaaaaaaaaaaaaaaaa"), _item("bbbbbbbbbbbbbbbbbbbbbbbb")],
        progress_note_ids=[
            "aaaaaaaaaaaaaaaaaaaaaaaa",
            "bbbbbbbbbbbbbbbbbbbbbbbb",
            "cccccccccccccccccccccccc",  # 抓到但未入选
        ],
    )
    refs, annotated, err = handoff_store.build_refs_from_run_result("runt1xxxx")
    assert err is None
    assert len(refs["note_ids"]) == 2, f"材料应只有 2 条，实际 {refs['note_ids']}"
    assert "cccccccccccccccccccccccc" not in refs["note_ids"]
    # notes 元信息必须与最终入选一一对应
    assert len(refs["notes"]) == 2
    assert {n["note_id"] for n in refs["notes"]} == set(refs["note_ids"])
    assert len(annotated) == 2


# ── T2：result.items 为空 → 材料仍为空（**禁止 fallback**）────────────────


def test_t2_empty_items_no_fallback_to_progress(roots):
    """T2：`result.items` 为空时**不得**回退 `progress.note_ids`。"""
    from app.services.research import handoff_store

    _write_run(
        roots,
        "runt2xxxx",
        items=[],
        progress_note_ids=["dddddddddddddddddddddddd", "eeeeeeeeeeeeeeeeeeeeeeee"],
    )
    refs, annotated, err = handoff_store.build_refs_from_run_result("runt2xxxx")
    assert err is None
    assert refs["note_ids"] == [], f"空入选集合必须如实为空，实际 {refs['note_ids']}"
    assert refs["notes"] == []
    assert annotated == []
    # run_ids 语义不变
    assert refs["run_id"] == "runt2xxxx" and refs["run_ids"] == ["runt2xxxx"]


# ── T3：result 缺失 / 读取失败 → 报错，不用 progress 冒充 ──────────────────


def test_t3_missing_result_reports_error(roots):
    """T3：run 存在但无 result → 明确报错，不得用 progress 冒充入选材料。"""
    from app.services.research import handoff_store

    _write_run(
        roots,
        "runt3xxxx",
        items=[],
        progress_note_ids=["ffffffffffffffffffffffff"],
        write_result=False,
    )
    refs, annotated, err = handoff_store.build_refs_from_run_result("runt3xxxx")
    assert err is not None, "无 result 时必须报错"
    assert "result" in err
    assert refs == {} and annotated == []


def test_t3_nonexistent_run_reports_error(roots):
    """T3b：run 完全不存在 → 明确报错。"""
    from app.services.research import handoff_store

    refs, annotated, err = handoff_store.build_refs_from_run_result("run_missing_xyz")
    assert err is not None and "不存在" in err
    assert refs == {} and annotated == []


# ── T4：合成 id 保留 run_id 关联与解析能力 ────────────────────────────────


def test_t4_synthetic_id_keeps_run_association(roots):
    """T4：无 URL 的 item → 合成 id `{run_id}#{index}`，且可被解析回。"""
    from app.services.research import handoff_store

    _write_run(
        roots,
        "runt4xxxx",
        items=[{"title": "无链接笔记", "content": "正文", "url": None}],
        progress_note_ids=["ffffffffffffffffffffffff"],
    )
    refs, annotated, err = handoff_store.build_refs_from_run_result("runt4xxxx")
    assert err is None
    assert refs["note_ids"] == ["runt4xxxx#0"]
    assert annotated[0]["_note_id"] == "runt4xxxx#0"

    # 合成 id 仍能解析回原 item
    items, err2 = handoff_store.resolve_evidence_items(refs)
    assert err2 is None and len(items) == 1
    assert items[0].title == "无链接笔记"


def test_t4_synthetic_id_without_run_id_is_rejected(roots):
    """T4b：合成 id 脱离 run_id → 必须被拒绝（既有守门不得被放松）。"""
    from app.services.research import handoff_store

    _write_run(roots, "runt4xxxxb", items=[{"title": "x", "content": "y", "url": None}])
    bad_items, bad_err = handoff_store.resolve_evidence_items(
        {"run_id": None, "run_ids": [], "note_ids": ["runt4xxxxb#0"]}
    )
    assert bad_items == []
    assert bad_err, "合成 id 无 run_id 必须报错"


# ── T5：sync-run-materials 后 material_refs == result.items ────────────────


def test_t5_sync_run_materials_matches_final_items(roots):
    """T5：正常同步流程后，材料集合 == 最终入选 items。"""
    from app.services.research import session_store
    from app.main import app
    from fastapi.testclient import TestClient

    _write_run(
        roots,
        "runt5xxxx",
        items=[_item("111111111111111111111111"), _item("222222222222222222222222")],
        progress_note_ids=[
            "111111111111111111111111",
            "222222222222222222222222",
            "333333333333333333333333",
        ],
    )

    client = TestClient(app)
    sid = client.post(
        "/research-sessions", json={"user_goal_raw": "龙珠师徒关系"}
    ).json()["research_session_id"]

    resp = client.post(
        f"/research-sessions/{sid}/sync-run-materials",
        json={"run_id": "runt5xxxx", "merge": True, "crawl_phase": "exploratory"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    assert body["note_ids"] == [
        "111111111111111111111111",
        "222222222222222222222222",
    ], "同步后的材料必须只含最终入选"
    assert "333333333333333333333333" not in body["note_ids"]

    # session 落盘的 material_refs 也必须一致
    sess = session_store.load_session(sid) or {}
    refs = sess.get("material_refs") or {}
    assert refs.get("note_ids") == body["note_ids"]
    assert len(refs.get("notes") or []) == len(refs["note_ids"])
    assert refs.get("run_id") == "runt5xxxx"


# ── T6：研究输入 == 材料索引 == run 最终 items（同一权威集合）─────────────


def test_t6_research_input_equals_index_equals_run_items(roots):
    """T6（核心回归）：研究输入 / 材料索引 / run 最终 items 三者集合全等。

    修复前：19 / 19 / 18 —— **不一致**，本测试会失败。
    修复后：18 / 18 / 18 —— 一致。
    """
    from app.services.research import handoff_store, research_read_service
    from app.services.research import session_store
    from app.services.research.research_topics_service import (
        resolve_material_note_ids,
    )

    final_ids = ["444444444444444444444444", "555555555555555555555555"]
    _write_run(
        roots,
        "runt6xxxx",
        items=[_item(i) for i in final_ids],
        progress_note_ids=final_ids + ["666666666666666666666666"],
    )

    # 造一个 Session：material_refs 由正常同步流程写入
    refs, _, _ = handoff_store.build_refs_from_run_result("runt6xxxx")
    sid = session_store.create_session(user_goal_raw="龙珠师徒关系")["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "material_refs": refs,
            "research_topics": {"note_ids_used": list(final_ids), "findings": []},
        },
    )

    # ① 研究综合器输入
    research_input = resolve_material_note_ids(session_store.load_session(sid) or {})
    # ② 材料索引
    index_ids = [i.note_id for i in research_read_service.list_note_index(sid)]
    # ③ run 最终入选
    run_item_ids = list(final_ids)

    assert set(research_input) == set(final_ids), f"研究输入应 == 最终入选，实际 {research_input}"
    assert set(index_ids) == set(final_ids), f"材料索引应 == 最终入选，实际 {index_ids}"
    assert set(research_input) == set(index_ids), "研究输入与材料索引必须完全一致"
    assert set(run_item_ids) == set(research_input), "run 最终 items 应 == 研究输入"
    assert len(research_input) == len(index_ids) == 2


# ── T7：合法的无来源 Run NoteBundle 引用仍可读取（不得误杀 Q3）────────────


def test_t7_legitimate_bundleless_run_reference_still_works(roots):
    """T7：无 run_id、只有 note_ids 的合法复用 → 仍可解析（Q3 不得被误杀）。"""
    from app.services.research import handoff_store
    from app.services.research import session_store

    nid = "777777777777777777777777"
    # 写一个真实 NoteBundle
    nb = {
        "note_id": nid,
        "title": "历史材料",
        "author": "作者",
        "url": f"https://www.xiaohongshu.com/search_result/{nid}",
        "raw_content": "正文内容",
        "comments_raw": ["评论一"],
        "meta_metrics": {"likes": 1, "collects": 0, "comments": 1},
        "body_analysis": None,
        "keyword_used": "旧关键词",
    }
    (roots["notes"] / f"{nid}.json").write_text(
        json.dumps(nb, ensure_ascii=False), encoding="utf-8"
    )

    items, err = handoff_store.resolve_evidence_items(
        {"run_id": None, "run_ids": [], "note_ids": [nid], "notes": []}
    )
    assert err is None, f"合法 NoteBundle 复用不得被拒绝，实际 err={err}"
    assert len(items) == 1
    assert items[0].title == "历史材料"


def test_t7_missing_bundle_is_rejected(roots):
    """T7b：Bundle 不存在 → 明确报错（既有守门不得被放松）。"""
    from app.services.research import handoff_store

    items, err = handoff_store.resolve_evidence_items(
        {"run_id": None, "run_ids": [], "note_ids": ["888888888888888888888888"]}
    )
    assert items == [] and err and "不存在" in err


# ── T8：材料索引口径 —— 历史 research_topics 不得污染当前材料列表 ────────


def test_t8_index_does_not_include_stale_research_materials(roots):
    """T8：索引用**严格口径** —— 旧结果的材料不重新出现在当前列表。

    ⚠️ 证据访问范围（宽松口径）**不**受影响 —— 旧证据仍可下钻。
    """
    from app.services.research import research_read_service
    from app.services.research import session_store

    current = "999999999999999999999999"
    stale = "aaaaaaaaaaaaaaaaaaaaaaaa"

    for nid, title in ((current, "当前材料"), (stale, "历史材料")):
        nb = {
            "note_id": nid,
            "title": title,
            "author": "作者",
            "url": None,
            "raw_content": "正文",
            "comments_raw": [],
            "meta_metrics": {"likes": 1, "collects": 0, "comments": 1},
            "body_analysis": None,
        }
        (roots["notes"] / f"{nid}.json").write_text(
            json.dumps(nb, ensure_ascii=False), encoding="utf-8"
        )

    sid = session_store.create_session(user_goal_raw="测试")["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "material_refs": {
                "run_id": "run_x",
                "run_ids": ["run_x"],
                "note_ids": [current],
                "notes": [
                    {
                        "note_id": current,
                        "crawl_phase": "exploratory",
                        "selected_for_writing": False,
                        "run_id": "run_x",
                    }
                ],
            },
            # 历史研究结果引用了另一篇材料
            "research_topics": {"note_ids_used": [current, stale], "findings": []},
        },
    )

    index_ids = [i.note_id for i in research_read_service.list_note_index(sid)]
    assert index_ids == [current], f"索引只应含当前材料，实际 {index_ids}"
    assert stale not in index_ids

    # 宽松口径（证据访问范围）仍应包含 stale —— 证据权限逻辑未被改动
    sess = session_store.load_session(sid) or {}
    allowed = research_read_service._allowed_note_ids(
        sess, sess.get("research_topics") or {}
    )
    assert stale in allowed and current in allowed


# ── T9：显式空 note_ids **不得**回退到历史 note_ids_used（情况 B）─────────


def test_t9_explicit_empty_note_ids_does_not_fall_back(roots):
    """T9（情况 B）：`note_ids` **明确为空** ⇒ 索引为空，**不回退**旧材料。

    场景：新一轮采集无任何入选材料（`result.items = []`），
    但 Session 里仍保留上一轮的 `research_topics.note_ids_used`。
    `sync-run-materials` **不清除** `research_topics` ⇒ 这个组合真实可达。

    ⚠️ 回退会把旧研究材料重新带进当前材料索引 —— 正是 C 阶段要消除的问题。
    """
    from app.services.research import research_read_service
    from app.services.research import session_store

    old = "bbbbbbbbbbbbbbbbbbbbbbbb"
    for nid, title in ((old, "上一轮材料"),):
        nb = {
            "note_id": nid,
            "title": title,
            "author": "作者",
            "url": None,
            "raw_content": "正文",
            "comments_raw": [],
            "meta_metrics": {"likes": 1, "collects": 0, "comments": 1},
            "body_analysis": None,
        }
        (roots["notes"] / f"{nid}.json").write_text(
            json.dumps(nb, ensure_ascii=False), encoding="utf-8"
        )

    sid = session_store.create_session(user_goal_raw="测试")["research_session_id"]
    session_store.patch_session(
        sid,
        {
            # ⚠️ **明确为空**（create_session 也会写这个形态）
            "material_refs": {
                "run_id": None,
                "run_ids": [],
                "note_ids": [],
                "notes": [],
            },
            # 上一轮的研究结果仍在（sync-run-materials 不清除它）
            "research_topics": {"note_ids_used": [old], "findings": []},
        },
    )

    index_ids = [i.note_id for i in research_read_service.list_note_index(sid)]
    assert index_ids == [], f"明确为空时索引必须为空，实际 {index_ids}"
    assert old not in index_ids


def test_t9b_missing_note_ids_key_still_falls_back(roots):
    """T9b（情况 A / 真历史兼容）：**字段缺失** ⇒ 仍回退旧材料。

    极老 Session 根本没有 `material_refs.note_ids` 这个键，
    兼容策略必须保留，否则这些 Session 的材料索引会全空。
    """
    from app.services.research import research_read_service
    from app.services.research import session_store

    old = "cccccccccccccccccccccccc"
    nb = {
        "note_id": old,
        "title": "极老 Session 材料",
        "author": "作者",
        "url": None,
        "raw_content": "正文",
        "comments_raw": [],
        "meta_metrics": {"likes": 1, "collects": 0, "comments": 1},
        "body_analysis": None,
    }
    (roots["notes"] / f"{old}.json").write_text(
        json.dumps(nb, ensure_ascii=False), encoding="utf-8"
    )

    sid = session_store.create_session(user_goal_raw="测试")["research_session_id"]
    # ⚠️ **整个 material_refs 缺失**（模拟极老 Session 的持久化形态）
    sess = session_store.load_session(sid) or {}
    sess.pop("material_refs", None)
    sess["research_topics"] = {"note_ids_used": [old], "findings": []}
    (roots["sessions"] / f"{sid}.json").write_text(
        json.dumps(sess, ensure_ascii=False), encoding="utf-8"
    )

    index_ids = [i.note_id for i in research_read_service.list_note_index(sid)]
    assert index_ids == [old], f"字段缺失时应兼容回退，实际 {index_ids}"


def test_t9c_material_refs_present_without_note_ids_key_falls_back(roots):
    """T9c：`material_refs` 在但**无 `note_ids` 键** ⇒ 同样视为字段缺失，兼容回退。"""
    from app.services.research import research_read_service
    from app.services.research import session_store

    old = "dddddddddddddddddddddddd"
    nb = {
        "note_id": old,
        "title": "老格式材料",
        "author": "作者",
        "url": None,
        "raw_content": "正文",
        "comments_raw": [],
        "meta_metrics": {"likes": 1, "collects": 0, "comments": 1},
        "body_analysis": None,
    }
    (roots["notes"] / f"{old}.json").write_text(
        json.dumps(nb, ensure_ascii=False), encoding="utf-8"
    )

    sid = session_store.create_session(user_goal_raw="测试")["research_session_id"]
    sess = session_store.load_session(sid) or {}
    sess["material_refs"] = {"run_id": None, "run_ids": [], "notes": []}  # 无 note_ids 键
    sess["research_topics"] = {"note_ids_used": [old], "findings": []}
    (roots["sessions"] / f"{sid}.json").write_text(
        json.dumps(sess, ensure_ascii=False), encoding="utf-8"
    )

    index_ids = [i.note_id for i in research_read_service.list_note_index(sid)]
    assert index_ids == [old], f"无 note_ids 键时应兼容回退，实际 {index_ids}"
