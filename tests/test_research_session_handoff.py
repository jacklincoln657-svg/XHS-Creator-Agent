# -*- coding: utf-8 -*-
"""研究会话 / 创作交接：存储、API、材料解析（无 LLM / 无爬）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.models.schemas import ResearchBrief
from app.services.research import handoff_store, session_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research.run_store import (
    create_run_record,
    new_run_id,
    save_result,
)


@pytest.fixture()
def session_root(tmp_path, monkeypatch):
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr(
        "app.services.research.run_store.RUNS_DIR", rdir
    )
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR", ndir
    )
    return {"sessions": sdir, "handoffs": hdir, "runs": rdir, "notes": ndir}


def _ready_brief(**kw) -> dict:
    base = ResearchBrief(
        status="ready",
        subject=kw.get("subject", "职场试用期"),
        task_goal=kw.get("task_goal", "搜集真实吐槽"),
        content_angle=kw.get("content_angle", "新人视角"),
        search_keywords=kw.get("search_keywords", ["试用期", "职场新人"]),
        confidence="medium",
    )
    return base.model_dump(mode="json")


def _apply_batch45_gates(sid: str, *, run_id: str, direction: str = "真实吐槽") -> None:
    """补齐 **S8 批次 4 / 4.5** 的两道写稿门禁所需的会话状态。

    ## ⚠️ 为什么需要（2026-12-03）
    批次 4 加了「当前任务创作承诺」权威门禁、批次 4.5 加了「写稿就绪」门禁
    ⇒ 会话必须具备**四样**才能走到被测逻辑：

    | # | 要求 | 字段 |
    |---|---|---|
    | 1 | 有效授权（带 `task_id`） | `research_authorization` |
    | 2 | 方向已确认 | `intent_pack.confirmed_title` |
    | 3 | 承诺绑定当前任务 | `intent_pack.creation_commit_task_id` |
    | 4 | 第二轮定向研究已完成 | `session.deep_dive` |

    ⚠️ **不改门禁** —— 门禁是批次 4/4.5 的既定正确行为
    （旧承诺不得自动证明「本次已决定创作」）⇒ 改门禁等于拆掉安全闸门。
    ⚠️ 用**生产代码的构造器**，避免手写字段名与真实结构漂移。
    """
    task_id = "task_test_session_handoff"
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
    session_store.save_session(rec)


def test_create_get_patch_session(session_root):
    rec = session_store.create_session(user_goal_raw="想了解试用期离职")
    sid = rec["research_session_id"]
    assert session_store.is_valid_session_id(sid)
    assert rec["messages"] and rec["messages"][0]["role"] == "user"

    loaded = session_store.load_session(sid)
    assert loaded["user_goal_raw"].startswith("想了解")

    patched = session_store.patch_session(
        sid,
        {
            "research_brief": _ready_brief(),
            "stage": "brief_ready",
            "append_message": {
                "role": "assistant",
                "content": "已生成 Brief",
                "kind": "status",
            },
        },
    )
    assert patched["stage"] == "brief_ready"
    assert patched["research_brief"]["subject"] == "职场试用期"
    assert len(patched["messages"]) >= 2


def test_invalid_session_id():
    assert session_store.load_session("../etc") is None
    assert session_store.load_session("short") is None


def test_handoff_requires_brief(session_root):
    rec = session_store.create_session(user_goal_raw="x")
    with pytest.raises(ValueError, match="research_brief"):
        handoff_store.create_handoff_from_session(rec["research_session_id"])


def test_evidence_resolve_from_run_and_filter(session_root):
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={"keywords": ["a"]})
    save_result(
        rid,
        {
            "target_count": 2,
            "count": 2,
            "used_keywords": ["a"],
            "items": [
                {
                    "title": "笔记甲",
                    "content": "正文甲",
                    "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaaaaaaaaaa",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                },
                {
                    "title": "笔记乙",
                    "content": "正文乙",
                    "url": "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbbbbbbbbbb",
                    "likes": 2,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                },
            ],
        },
    )
    items, err = handoff_store.resolve_evidence_items(
        {"run_id": rid, "note_ids": []}
    )
    assert err is None and len(items) == 2

    items2, err2 = handoff_store.resolve_evidence_items(
        {
            "run_id": rid,
            "note_ids": ["aaaaaaaaaaaaaaaaaaaaaaaa"],
        }
    )
    assert err2 is None and len(items2) == 1
    assert items2[0].title == "笔记甲"

    items3, err3 = handoff_store.resolve_evidence_items(
        {"run_id": rid, "note_ids": ["zzzzzzzzzzzzzzzzzzzzzzzz"]}
    )
    assert items3 == [] and err3 and "无法" in err3 and "zzzzzzzzzzzzzzzzzzzzzzzz" in err3


def test_evidence_does_not_silent_swap_runs(session_root):
    rid_a = new_run_id()
    rid_b = new_run_id()
    create_run_record(run_id=rid_a, request_payload={})
    create_run_record(run_id=rid_b, request_payload={})
    save_result(
        rid_a,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": [],
            "items": [
                {
                    "title": "A",
                    "content": "a",
                    "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaaaaaaaaaa",
                    "likes": 0,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )
    save_result(
        rid_b,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": [],
            "items": [
                {
                    "title": "B",
                    "content": "b",
                    "url": "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbbbbbbbbbb",
                    "likes": 0,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )
    # 指定 A 的 run + B 的 note_id → 失败，不得返回 B
    items, err = handoff_store.resolve_evidence_items(
        {
            "run_id": rid_a,
            "note_ids": ["bbbbbbbbbbbbbbbbbbbbbbbb"],
        }
    )
    assert err is not None
    assert items == []


def test_create_handoff_and_api(session_root):
    from app.main import app

    rid = new_run_id()
    create_run_record(
        run_id=rid,
        request_payload={},
        research_brief=_ready_brief(),
    )
    save_result(
        rid,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": ["试用期"],
            "items": [
                {
                    "title": "试用期感想",
                    "content": "很难",
                    "url": "https://www.xiaohongshu.com/explore/cccccccccccccccccccccccc",
                    "likes": 10,
                    "favorites": 1,
                    "comments": 2,
                    "tags": ["职场"],
                }
            ],
        },
    )

    sess = session_store.create_session(user_goal_raw="试用期")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": _ready_brief(),
            "stage": "materials_ready",
            "append_run_id": rid,
            "material_refs": {
                "run_id": rid,
                "note_ids": ["cccccccccccccccccccccccc"],
            },
            "selected_opportunity": {
                "preview_id": "prev1",
                "index": 0,
                "title": "真实吐槽",
            },
        },
    )
    _apply_batch45_gates(sid, run_id=rid)

    handoff = handoff_store.create_handoff_from_session(
        sid, constraints="少写方法论"
    )
    assert handoff["handoff_id"]
    assert handoff["evidence_resolve_ok"] is True
    assert handoff["evidence_item_count"] == 1
    assert handoff["constraints"] == "少写方法论"

    client = TestClient(app)
    r = client.get(f"/creation-handoffs/{handoff['handoff_id']}")
    assert r.status_code == 200
    body = r.json()
    assert body["resolve_ok"] is True
    assert len(body["items"]) == 1
    assert body["items"][0]["title"] == "试用期感想"
    assert body["handoff"]["research_session_id"] == sid


def test_create_handoff_rejects_unselected_exploratory(session_root):
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=_ready_brief())
    save_result(
        rid,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": [],
            "items": [
                {
                    "title": "摸底噪声",
                    "content": "无关",
                    "url": "https://www.xiaohongshu.com/explore/dddddddddddddddddddddddd",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )
    sess = session_store.create_session(user_goal_raw="游戏")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": _ready_brief(),
            "stage": "sample_ready",
            "append_run_id": rid,
            "material_refs": {
                "run_id": rid,
                "run_ids": [rid],
                "note_ids": ["dddddddddddddddddddddddd"],
                "notes": [
                    {
                        "note_id": "dddddddddddddddddddddddd",
                        "crawl_phase": "exploratory",
                        "selected_for_writing": False,
                        "run_id": rid,
                    }
                ],
            },
            "intent_pack": {
                "confirmed_title": "氛围向",
                "ready_for_targeted_crawl": True,
            },
        },
    )
    _apply_batch45_gates(sid, run_id=rid)
    # ⚠️ A+B（GPT-6 批准）：未选材料 ⇒ **直接拒绝创建 Handoff**。
    #   旧行为是「创建一个 evidence_resolve_ok=False 的失败态 Handoff」，
    #   那会留下状态错误的半成品并把 Session 误标为 stage="confirmed"。
    #   新行为：在分配 handoff_id / 写盘 / 推进 stage **之前**抛错。
    with pytest.raises(ValueError) as exc:
        handoff_store.create_handoff_from_session(sid)
    assert "no_material_selected" in str(exc.value)
    # 不得落盘任何 Handoff 文件
    assert not list(session_root["handoffs"].glob("*.json"))
    # 不得推进 stage
    assert session_store.load_session(sid).get("stage") != "confirmed"


def test_api_session_crud(session_root):
    from app.main import app

    client = TestClient(app)
    r = client.post(
        "/research-sessions",
        json={"user_goal_raw": "找选题", "account_id": "acct1"},
    )
    assert r.status_code == 200
    sid = r.json()["research_session_id"]

    r2 = client.get(f"/research-sessions/{sid}")
    assert r2.status_code == 200
    assert r2.json()["user_goal_raw"] == "找选题"

    r3 = client.patch(
        f"/research-sessions/{sid}",
        json={
            "stage": "clarifying",
            "append_message": {
                "role": "assistant",
                "content": "请问更具体的对象？",
                "kind": "clarify",
            },
        },
    )
    assert r3.status_code == 200
    assert r3.json()["stage"] == "clarifying"
    assert len(r3.json()["messages"]) >= 2

    bad = client.get("/research-sessions/not-a-valid-id")
    assert bad.status_code == 400

    missing = client.get(
        "/research-sessions/" + ("a" * 32)
    )
    assert missing.status_code == 404


def test_evidence_no_url_uses_run_index(session_root):
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={})
    save_result(
        rid,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": [],
            "items": [
                {
                    "title": "无链接笔记",
                    "content": "只有正文",
                    "url": None,
                    "likes": 0,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )
    refs, annotated, err = handoff_store.build_refs_from_run_result(rid)
    assert err is None
    assert annotated[0]["_note_id"] == f"{rid}#0"
    items, err2 = handoff_store.resolve_evidence_items(refs)
    assert err2 is None and len(items) == 1
    assert items[0].title == "无链接笔记"

    # 无效合成 id
    bad_items, bad_err = handoff_store.resolve_evidence_items(
        {"run_id": rid, "run_ids": [rid], "note_ids": [f"{rid}#9"]}
    )
    assert bad_items == [] and bad_err and "越界" in bad_err


def test_crawl_preview_persist_and_message_append_api(session_root):
    from app.main import app

    client = TestClient(app)
    sid = client.post(
        "/research-sessions", json={"user_goal_raw": "目标"}
    ).json()["research_session_id"]

    r = client.patch(
        f"/research-sessions/{sid}",
        json={
            "stage": "brief_ready",
            "research_brief": _ready_brief(),
            "crawl_preview": {
                "preview_id": "a" * 32,
                "scope_fingerprint": "b" * 64,
                "composed_query": "目标",
                "effective_keywords": ["试用期"],
                "scope_body": {"user_query": "目标", "target_count": 20},
                "expires_at": None,
            },
        },
    )
    assert r.status_code == 200
    assert r.json()["crawl_preview"]["preview_id"] == "a" * 32
    assert r.json()["crawl_preview"]["scope_fingerprint"] == "b" * 64

    before = len(r.json()["messages"])
    r2 = client.post(
        f"/research-sessions/{sid}/messages",
        json={
            "role": "assistant",
            "content": "已恢复预览",
            "kind": "status",
            "action": "preview_restore",
            "ref_id": "a" * 32,
        },
    )
    assert r2.status_code == 200
    assert len(r2.json()["messages"]) == before + 1
    assert r2.json()["messages"][-1]["action"] == "preview_restore"


def test_sync_run_materials_merges_without_dropping_old(session_root):
    from app.main import app

    client = TestClient(app)
    sid = client.post(
        "/research-sessions", json={"user_goal_raw": "merge"}
    ).json()["research_session_id"]

    rid1 = new_run_id()
    rid2 = new_run_id()
    create_run_record(run_id=rid1, request_payload={})
    create_run_record(run_id=rid2, request_payload={})
    save_result(
        rid1,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": [],
            "items": [
                {
                    "title": "旧材料",
                    "content": "old",
                    "url": "https://www.xiaohongshu.com/explore/111111111111111111111111",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )
    save_result(
        rid2,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": [],
            "items": [
                {
                    "title": "新材料",
                    "content": "new",
                    "url": "https://www.xiaohongshu.com/explore/222222222222222222222222",
                    "likes": 2,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )

    s1 = client.post(
        f"/research-sessions/{sid}/sync-run-materials",
        json={"run_id": rid1, "merge": True},
    )
    assert s1.status_code == 200 and not s1.json()["error"]
    s2 = client.post(
        f"/research-sessions/{sid}/sync-run-materials",
        json={"run_id": rid2, "merge": True},
    )
    assert s2.status_code == 200 and not s2.json()["error"]
    refs = s2.json()["session"]["material_refs"]
    assert rid1 in refs["run_ids"] and rid2 in refs["run_ids"]
    assert len(refs["note_ids"]) >= 2

    # 跨 session 不污染
    sid_b = client.post(
        "/research-sessions", json={"user_goal_raw": "other"}
    ).json()["research_session_id"]
    other = client.get(f"/research-sessions/{sid_b}").json()
    assert not (other.get("material_refs") or {}).get("run_ids")


def test_topic_research_html_exists():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "static"
    html = (root / "topic_research.html").read_text(encoding="utf-8")
    core = (root / "js" / "topic_research_core.js").read_text(encoding="utf-8")
    # Phase3：API 路径在 ESM core；页面以 type=module 引入
    assert 'type="module"' in html
    assert "/static/js/topic_research_core.js" in html
    assert "session_id" in html
    assert "topicApi" in html
    assert "research-sessions" in core
    assert "/local-crawl/previews" in core
    assert "/local-crawl/runs" in core
    assert "content-opportunities/preview" not in core
    assert "sync-run-materials" in core
    assert "discovery-brief" in core
    assert "material-chat" in core
    assert "handoff" in core
    assert "基于当前材料" in html or "当前样本" in html
    assert "btnGoCreate" in html
    assert "create_mode=assisted" in html
    assert "audience_need" in html
    assert "novelty" in html
    assert "DEFAULT_RESEARCH_COUNT" in core
    assert "isValidOppIndex" in core
