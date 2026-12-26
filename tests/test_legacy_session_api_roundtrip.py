# -*- coding: utf-8 -*-
"""API 级往返测试：旧 Session 选材语义在**真实 FastAPI 序列化**下的表现。

## 为什么需要这个文件（补上 S8 的测试盲区）

上一轮「旧 Session 默认全选修复」有 **105 个前端单测全绿**，但真人走查仍是 **0/20**。
根因：前端单测**直接喂裸 JSON**，绕过了 **Pydantic + FastAPI `response_model`** 序列化：

```
磁盘旧数据:  {'note_id': 'n1'}                       ← 无 selected_for_writing
API 返回:    {'note_id': 'n1', 'selected_for_writing': False}   ← Pydantic 补的默认值
```

⇒ 「字段缺失」这一信息**在 API 边界上就丢了** ⇒ 前端永远判不出旧数据。

## 本文件覆盖（真实 TestClient + 真实 response_model）

| 场景 | 期望 |
|---|---|
| 旧数据（字段全部缺失） | 识别为旧数据 ⇒ 默认全选；后端交付全部材料 |
| 显式全 false | 页面显示全部未选；后端拒绝创建 Handoff（`no_material_selected`） |
| 混合 true/false | 页面与 Handoff 都只认**明确选中**的材料 |

## 完整数据路径（不只测 GET）

```
磁盘旧数据
  ↓ GET（真实 response_model 序列化）
前端选材逻辑（用**前端实际收到的** JSON 判定）
  ↓ PATCH（真实 request_model 反序列化 + model_dump）
磁盘重新读取
  ↓
创建 Handoff
  ↓
检查最终交付材料
```

## 纪律

⚠️ **不预设实现方案**（不要求必须用 `null`、也不要求必须用额外布尔字段）。
本文件只断言**可观察行为**：
- 旧数据与「用户明确全部取消」**必须始终可区分**
- 页面显示的选材集合 **必须** 与最终 Handoff 交付的材料集合一致

⚠️ **不为了让测试通过而修改生产代码** —— 本文件**只读**生产代码。
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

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
        "subject": "旧 Session 题材",
        "domain": "域",
        "task_goal": "任务目标",
        "content_angle": "",
        "search_keywords": ["k1"],
        "confidence": "medium",
        "creation_goal": "写一篇旧会话的稿子",
    }


def _make_run_with_notes(n: int = 20) -> tuple[str, list[str]]:
    """建一个 run，并在 run result 里存 n 篇笔记（供 Handoff 解析材料）。"""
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


def _seed_session(
    *,
    note_ids: list[str],
    run_id: str,
    notes: list[dict],
    sid: str | None = None,
) -> str:
    """**直接写磁盘**（绕过 Pydantic），确保能造出「字段缺失」的旧数据。

    ⚠️ `sid` 必须唯一 —— 否则后一次 seed 会**覆盖**前一次（同一文件）。
    """
    sid = sid or ("a" * 32)
    rec = {
        "research_session_id": sid,
        "user_goal_raw": "旧会话",
        "stage": "materials_ready",
        "messages": [],
        "research_brief": _ready_brief(),
        "material_refs": {
            "run_id": run_id,
            "run_ids": [run_id],
            "note_ids": list(note_ids),
            "notes": notes,
        },
    }
    session_store.save_session(rec)
    return sid


def _disk_notes(sid: str) -> list[dict]:
    rec = session_store.load_session(sid) or {}
    return list((rec.get("material_refs") or {}).get("notes") or [])


def _api_notes(client: TestClient, sid: str) -> list[dict]:
    """**前端实际收到**的材料元信息（经过真实 response_model 序列化）。"""
    r = client.get(f"/research-sessions/{sid}")
    assert r.status_code == 200, r.text
    return list((r.json().get("material_refs") or {}).get("notes") or [])


def _frontend_selected(notes: list[dict]) -> set[str]:
    """**已废弃** —— 不再在 Python 里复制 JavaScript 逻辑。

    ⚠️ 审核方要求：「前端测试要把 API 返回的 `null` 数据交给**实际的**
    `buildMaterialSelectionMap()`，不要再用 Python 复制一遍 JavaScript 逻辑」。

    ⇒ 真实的前端判定由 `tests/front/research_view.test.mjs` 消费
    **本文件产出的真实 API 响应 fixture** 来完成。
    本函数仅作为**对照基线**保留，用于在 Python 侧独立确认「API 语义」。
    """
    selected_map: dict[str, bool] = {}
    has_explicit = False
    total = 0
    for n in notes:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("note_id") or "").strip()
        if not nid:
            continue
        total += 1
        raw = n.get("selected_for_writing")
        if raw is not None:
            has_explicit = True
            selected_map[nid] = raw is True

    legacy_default_all = total > 0 and not has_explicit
    if legacy_default_all:
        for n in notes:
            if not isinstance(n, dict):
                continue
            nid = str(n.get("note_id") or "").strip()
            if nid:
                selected_map[nid] = True
    return {nid for nid, sel in selected_map.items() if sel}


# ── 产出「真实 API 响应」fixture，供前端测试消费 ────────────────────────────

FIXTURE_DIR = Path(__file__).parent / "front" / "fixtures"


def _dump_api_fixtures(api_root) -> dict:
    """用**真实 TestClient** 跑三个场景，把**真实 API 响应**写成 fixture。

    ⇒ 前端测试直接消费这些 JSON，交给**实际的** `buildMaterialSelectionMap()`。
    ⇒ 打通「后端 API 序列化 ↔ 前端判定」的边界，不再有测试盲区。
    """
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(20)

    cases = {
        # 旧数据：磁盘上字段缺失
        "legacy_missing": [
            {"note_id": nid, "crawl_phase": "exploratory", "run_id": rid} for nid in note_ids
        ],
        # 新数据：显式全 false
        "explicit_all_false": [
            {
                "note_id": nid,
                "crawl_phase": "exploratory",
                "selected_for_writing": False,
                "run_id": rid,
            }
            for nid in note_ids
        ],
        # 混合：前 5 篇 true，其余 false
        "mixed": [
            {
                "note_id": nid,
                "crawl_phase": "exploratory",
                "selected_for_writing": nid in set(note_ids[:5]),
                "run_id": rid,
            }
            for nid in note_ids
        ],
    }

    out = {}
    for idx, (name, notes) in enumerate(cases.items()):
        # ⚠️ sid 必须唯一，否则后一次 seed 覆盖前一次
        sid = _seed_session(
            note_ids=note_ids,
            run_id=rid,
            notes=notes,
            sid=chr(ord("a") + idx) * 32,
        )
        api_notes = _api_notes(client, sid)
        out[name] = {
            "case": name,
            "note_ids": list(note_ids),
            "api_material_refs_notes": api_notes,
            "expected_selected": sorted(_frontend_selected(api_notes)),
        }

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    for name, payload in out.items():
        (FIXTURE_DIR / f"api_selection_{name}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    return out


def test_api_fixtures_generated_for_frontend(api_root):
    """产出真实 API 响应 fixture（供前端测试消费真实 JS 函数）。"""
    out = _dump_api_fixtures(api_root)
    assert set(out) == {"legacy_missing", "explicit_all_false", "mixed"}

    # 旧数据：API 返回必须能被识别为「未设置」
    legacy = out["legacy_missing"]["api_material_refs_notes"]
    assert all(n.get("selected_for_writing") is None for n in legacy), (
        f"旧数据经 API 后应为 null（未设置），实际 {legacy[0]}"
    )
    # 显式 false 必须仍是 false
    explicit = out["explicit_all_false"]["api_material_refs_notes"]
    assert all(n.get("selected_for_writing") is False for n in explicit)

    for name in out:
        assert (FIXTURE_DIR / f"api_selection_{name}.json").exists()


# ── 场景 1：旧数据（字段全部缺失）──────────────────────────────────────────


def test_scenario1_legacy_missing_field_api_roundtrip(api_root):
    """旧数据：字段全部缺失。

    期望：**经过 API 后仍能识别为旧数据** ⇒ 前端默认全选 ⇒ Handoff 交付全部材料。
    """
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(20)
    notes = [{"note_id": nid, "crawl_phase": "exploratory", "run_id": rid} for nid in note_ids]
    sid = _seed_session(note_ids=note_ids, run_id=rid, notes=notes)

    # ── 前置：磁盘上确实是「字段缺失」 ──
    disk = _disk_notes(sid)
    assert len(disk) == 20
    assert all("selected_for_writing" not in n for n in disk), "磁盘必须是旧数据形态"

    # ── GET（真实 response_model 序列化）──
    api = _api_notes(client, sid)
    assert len(api) == 20

    # ⚠️ 关键断言：**API 返回后必须仍能区分「缺失」与「显式 false」**
    #   当前实现会失败（见报告 §三）—— 这正是本文件要暴露的问题。
    distinguishable = all(
        ("selected_for_writing" not in n) or (n.get("selected_for_writing") is None)
        for n in api
    )
    assert distinguishable, (
        "❌ API 往返后丢失了「未设置」信息：前端无法识别旧数据。"
        f"实际返回样例: {api[0]}"
    )

    # ── 前端判定 ⇒ 应为全选 ──
    selected = _frontend_selected(api)
    assert len(selected) == 20, f"旧数据应默认全选，实际选中 {len(selected)} 篇"

    # ── PATCH（真实 request_model 反序列化 + model_dump）──
    r = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": sorted(selected)},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["selected_count"] == 20, body
    assert body["total_count"] == 20, body

    # ── 重新读磁盘：旧数据**不得**变成「显式全 false」──
    after = _disk_notes(sid)
    assert len(after) == 20
    assert all(n.get("selected_for_writing") is True for n in after), (
        "❌ 旧数据在 API 往返后被写成了非选中状态"
    )

    # ── 创建 Handoff：应交付全部 20 篇 ──
    r2 = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r2.status_code == 200, r2.text
    hid = r2.json()["handoff_id"]
    r3 = client.get(f"/creation-handoffs/{hid}")
    assert r3.status_code == 200, r3.text
    res = r3.json()
    assert res["resolve_ok"] is True, res.get("resolve_error")
    assert len(res["items"]) == 20, f"旧数据应交付全部材料，实际 {len(res['items'])} 篇"


# ── 场景 2：显式全部 false ────────────────────────────────────────────────


def test_scenario2_explicit_all_false_api_roundtrip(api_root):
    """显式全 false：页面显示全部未选；后端拒绝创建 Handoff。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(20)
    notes = [
        {"note_id": nid, "crawl_phase": "exploratory", "selected_for_writing": False, "run_id": rid}
        for nid in note_ids
    ]
    sid = _seed_session(note_ids=note_ids, run_id=rid, notes=notes)

    # ── GET ──
    api = _api_notes(client, sid)
    assert len(api) == 20
    # 显式 false 必须**保留为 false**，不得变成 null / 缺失
    assert all(n.get("selected_for_writing") is False for n in api), (
        f"显式 false 被改写了：{api[0]}"
    )

    # ── 前端判定 ⇒ 应为 0 篇 ──
    selected = _frontend_selected(api)
    assert selected == set(), f"显式全 false 应显示全部未选，实际选中 {selected}"

    # ── 不得触发旧数据默认全选 ──
    r = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": sorted(selected)},
    )
    assert r.status_code == 200, r.text
    assert r.json()["selected_count"] == 0, r.json()

    # ── 创建 Handoff：必须被拒绝（no_material_selected）──
    handoffs_before = len(list(api_root["handoffs"].glob("*.json")))
    r2 = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r2.status_code >= 400, f"显式全 false 时创建 Handoff 必须被拒绝，实际 {r2.status_code}"
    assert r2.json().get("detail") == "no_material_selected", r2.json()
    assert len(list(api_root["handoffs"].glob("*.json"))) == handoffs_before, (
        "被拒绝时不得落盘 Handoff"
    )


# ── 场景 3：混合 true / false ────────────────────────────────────────────


def test_scenario3_mixed_true_false_api_roundtrip(api_root):
    """混合：页面与 Handoff 都只认**明确选中**的材料。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(20)
    picked = set(note_ids[:5])
    notes = [
        {
            "note_id": nid,
            "crawl_phase": "exploratory",
            "selected_for_writing": nid in picked,
            "run_id": rid,
        }
        for nid in note_ids
    ]
    sid = _seed_session(note_ids=note_ids, run_id=rid, notes=notes)

    # ── GET ──
    api = _api_notes(client, sid)
    assert len(api) == 20

    # ── 前端判定 ⇒ 恰好 5 篇 ──
    selected = _frontend_selected(api)
    assert selected == picked, f"混合状态应只认明确选中的 5 篇，实际 {len(selected)} 篇"

    # ── PATCH 回传（模拟页面保存）──
    r = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": sorted(selected)},
    )
    assert r.status_code == 200, r.text
    assert r.json()["selected_count"] == 5, r.json()

    # ── 重新读磁盘：显式 false 必须仍是 false ──
    after = {n["note_id"]: n.get("selected_for_writing") for n in _disk_notes(sid)}
    assert after[note_ids[0]] is True
    assert after[note_ids[-1]] is False, "显式 false 不得被改写"

    # ── Handoff：只交付 5 篇 ──
    r2 = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r2.status_code == 200, r2.text
    hid = r2.json()["handoff_id"]
    r3 = client.get(f"/creation-handoffs/{hid}")
    assert r3.status_code == 200, r3.text
    res = r3.json()
    assert res["resolve_ok"] is True, res.get("resolve_error")
    assert len(res["items"]) == 5, f"应交付 5 篇，实际 {len(res['items'])} 篇"

    # ── Session 的研究材料集合不得被缩减 ──
    disk = _disk_notes(sid)
    assert len(disk) == 20, "研究材料集合不得因选材而缩减"


# ── 场景 4：旧数据与「用户明确全部取消」必须始终可区分 ────────────────────


def test_scenario4_legacy_vs_explicit_all_false_distinguishable(api_root):
    """核心不变量：**旧数据** 与 **用户明确全部取消** 在 API 往返后必须可区分。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(20)

    # 旧数据
    sid_legacy = _seed_session(
        note_ids=note_ids,
        run_id=rid,
        notes=[{"note_id": nid, "crawl_phase": "exploratory", "run_id": rid} for nid in note_ids],
        sid="a" * 32,
    )
    # 显式全 false
    sid_false = _seed_session(
        note_ids=note_ids,
        run_id=rid,
        notes=[
            {"note_id": nid, "crawl_phase": "exploratory", "selected_for_writing": False, "run_id": rid}
            for nid in note_ids
        ],
        sid="b" * 32,
    )

    api_legacy = _api_notes(client, sid_legacy)
    api_false = _api_notes(client, sid_false)

    # ⚠️ 两者的 API 响应必须**可区分**
    legacy_is_unset = all(
        ("selected_for_writing" not in n) or (n.get("selected_for_writing") is None)
        for n in api_legacy
    )
    false_is_explicit = all(n.get("selected_for_writing") is False for n in api_false)
    assert legacy_is_unset, (
        "❌ 旧数据的「未设置」语义在 API 后丢失 —— 无法与「用户全部取消」区分。"
        f"实际返回: {api_legacy[0]}"
    )
    assert false_is_explicit, f"显式 false 被改写: {api_false[0]}"

    # ⇒ 前端判定结果必须不同
    sel_legacy = _frontend_selected(api_legacy)
    sel_false = _frontend_selected(api_false)
    assert sel_legacy != sel_false, (
        f"❌ 旧数据与显式全 false 在前端表现相同（都是 {len(sel_legacy)} 篇）"
    )
    assert len(sel_legacy) == 20
    assert sel_false == set()

    # ⇒ 后端行为也必须不同：旧数据可建 Handoff，显式全 false 必须被拒
    r_legacy = client.post(f"/research-sessions/{sid_legacy}/handoff", json={})
    assert r_legacy.status_code == 200, (
        f"旧数据应能创建 Handoff（交付全部材料），实际 {r_legacy.status_code} {r_legacy.text}"
    )
    r_false = client.post(f"/research-sessions/{sid_false}/handoff", json={})
    assert r_false.status_code >= 400, "显式全 false 时创建 Handoff 必须被拒绝"
    assert r_false.json().get("detail") == "no_material_selected", r_false.json()


# ── 场景 5：通用 PATCH 回传 material_refs 的往返语义 ─────────────────────


def test_scenario5_generic_patch_material_refs_roundtrip(api_root):
    """通用 `PATCH /research-sessions/{id}` 回传 `material_refs` 时的语义。

    ⚠️ 这是审计发现的**高危链路**：`ResearchSessionPatchRequest` →
    `_dump_nested()` → `mr.model_dump()`（**不带 exclude_none**）→ 落盘。

    期望：旧数据经这条链路往返后，**不得**变成「显式全 false」
    （那会让旧会话从「交全部材料」变成「交零篇」，且绕过 `no_material_selected`）。
    """
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(20)
    notes = [{"note_id": nid, "crawl_phase": "exploratory", "run_id": rid} for nid in note_ids]
    sid = _seed_session(note_ids=note_ids, run_id=rid, notes=notes)

    # 模拟前端拿到 API 响应后原样回传
    api = _api_notes(client, sid)
    r = client.patch(
        f"/research-sessions/{sid}",
        json={
            "material_refs": {
                "run_id": rid,
                "run_ids": [rid],
                "note_ids": list(note_ids),
                "notes": api,
            }
        },
    )
    assert r.status_code == 200, r.text

    after = _disk_notes(sid)
    assert len(after) == 20
    all_explicit_false = all(n.get("selected_for_writing") is False for n in after)
    assert not all_explicit_false, (
        "❌ 旧数据经通用 PATCH 往返后被写成了「显式全 false」—— "
        "旧会话将从「交付全部材料」变成「交付零篇」，并绕过 no_material_selected 闸门"
    )
    # ⚠️ 必须**键本身不存在**（不是值为 None）——
    #    值为 None 也会被 `has_explicit_flag` 判 True（旧会话从「回退全量」变成「交零篇」）。
    all_key_absent = all("selected_for_writing" not in n for n in after)
    assert all_key_absent, (
        "❌ 旧数据经通用 PATCH 往返后仍带 selected_for_writing 键 —— "
        "`has_explicit_flag` 会判 True（旧会话从「回退全量」变成「交零篇」）"
        f"样例: {after[0]}"
    )

    # ⇒ 后端仍应能创建 Handoff 并交付全部材料
    r2 = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r2.status_code == 200, f"{r2.status_code} {r2.text}"
    hid = r2.json()["handoff_id"]
    r3 = client.get(f"/creation-handoffs/{hid}")
    assert r3.json()["resolve_ok"] is True, r3.json().get("resolve_error")
    assert len(r3.json()["items"]) == 20, f"实际交付 {len(r3.json()['items'])} 篇"


# ── 场景 6：专用 material-selection 接口的往返 ────────────────────────────


def test_scenario6_material_selection_endpoint_roundtrip(api_root):
    """专用接口：选材集合**精确设置**，研究材料集合不变。"""
    client = api_root["client"]
    rid, note_ids = _make_run_with_notes(20)
    notes = [
        {"note_id": nid, "crawl_phase": "exploratory", "selected_for_writing": True, "run_id": rid}
        for nid in note_ids
    ]
    sid = _seed_session(note_ids=note_ids, run_id=rid, notes=notes)

    picked = sorted(note_ids[:5])

    # 20 → 5
    r = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": picked},
    )
    assert r.status_code == 200, r.text
    assert r.json()["selected_count"] == 5
    assert r.json()["total_count"] == 20
    assert set(r.json()["selected_note_ids"]) == set(picked)

    # 5 → 3
    picked3 = sorted(note_ids[:3])
    r = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": picked3},
    )
    assert r.json()["selected_count"] == 3

    # 研究材料集合不变
    rec = session_store.load_session(sid)
    assert len(rec["material_refs"]["note_ids"]) == 20
    assert len(rec["material_refs"]["notes"]) == 20

    # 非法 ID ⇒ 422 且零写入
    before = session_store.load_session(sid)
    r_bad = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": [note_ids[0], "not_a_real_note_id"]},
    )
    assert r_bad.status_code == 422, r_bad.text
    after = session_store.load_session(sid)
    assert json.dumps(after["material_refs"], sort_keys=True) == json.dumps(
        before["material_refs"], sort_keys=True
    ), "非法 ID 必须零写入"

    # 全部取消 ⇒ 清空但研究集合不变
    r0 = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": []},
    )
    assert r0.status_code == 200, r0.text
    assert r0.json()["selected_count"] == 0
    rec = session_store.load_session(sid)
    assert len(rec["material_refs"]["note_ids"]) == 20, "研究材料集合不得变"

    # 全部取消 ⇒ Handoff 被拒绝
    r_h = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r_h.status_code >= 400
    assert r_h.json().get("detail") == "no_material_selected", r_h.json()

    # 重选 5 篇 ⇒ 恢复正常
    r5 = client.patch(
        f"/research-sessions/{sid}/material-selection",
        json={"selected_note_ids": picked},
    )
    assert r5.json()["selected_count"] == 5
    r_h2 = client.post(f"/research-sessions/{sid}/handoff", json={})
    assert r_h2.status_code == 200, r_h2.text
    hid = r_h2.json()["handoff_id"]
    r3 = client.get(f"/creation-handoffs/{hid}")
    assert len(r3.json()["items"]) == 5, len(r3.json()["items"])
