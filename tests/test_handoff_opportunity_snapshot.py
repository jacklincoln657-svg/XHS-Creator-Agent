# -*- coding: utf-8 -*-
"""CreationHandoff 机会快照：过期 preview 仍可恢复；Writer 优先快照（无 LIVE_LLM）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import AgentRunRequest, OpportunityCandidate, ResearchBrief
from app.services import agent_service as ag
from app.services.content_opportunity import format_selected_opportunity_block
from app.services.opportunity_preview_store import save_opportunity_preview
from app.services.research import handoff_store, session_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research.run_store import create_run_record, new_run_id, save_result


@pytest.fixture()
def session_root(tmp_path, monkeypatch):
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    pdir = tmp_path / "opportunity_previews"
    sdir.mkdir()
    hdir.mkdir()
    rdir.mkdir()
    ndir.mkdir()
    pdir.mkdir()
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)
    monkeypatch.setattr(
        "app.services.opportunity_preview_store.PREVIEW_DIR", pdir
    )
    return {"sessions": sdir, "handoffs": hdir, "runs": rdir, "previews": pdir}


def _brief(**kw):
    return ResearchBrief(
        status="ready",
        subject=kw.get("subject", "职场试用期"),
        task_goal=kw.get("task_goal", "写真实吐槽"),
        content_angle=kw.get("content_angle", "新人视角"),
        search_keywords=["试用期"],
        confidence="medium",
    ).model_dump(mode="json")


def _opp(title="真实吐槽角度", index=0):
    return {
        "index": index,
        "title": title,
        "audience_need": "想知道试用期能不能熬",
        "novelty": "少写鸡汤",
        "limitations": "单笔记",
        "claim_type": "interpretation",
        "evidence_strength": "medium",
        "evidence": [
            {
                "kind": "note",
                "text": "入职三个月很累",
                "note_id": "cccccccccccccccccccccccc",
                "note_title": "试用期感想",
            }
        ],
    }


def _seed_run_and_session(
    *,
    selected=None,
    preview_id=None,
    expire_preview=False,
    with_live_preview=True,
):
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=_brief())
    save_result(
        rid,
        {
            "count": 1,
            "items": [
                {
                    "title": "试用期感想",
                    "content": "很难",
                    "url": "https://www.xiaohongshu.com/explore/cccccccccccccccccccccccc",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 1,
                    "tags": [],
                }
            ],
        },
    )
    pid = preview_id or ("snapprev" + rid[:8])
    if with_live_preview:
        now = datetime.now(timezone.utc)
        exp = now - timedelta(hours=1) if expire_preview else now + timedelta(hours=5)
        save_opportunity_preview(
            {
                "preview_id": pid,
                "created_at": now.isoformat(timespec="seconds"),
                "expires_at": exp.isoformat(timespec="seconds"),
                "opportunities": [_opp()],
                "limitations": [],
                "observed_facts": [],
                "degraded": [],
            }
        )
    sess = session_store.create_session(user_goal_raw="试用期")
    sid = sess["research_session_id"]
    sel = selected
    if sel is None:
        sel = {
            "preview_id": pid,
            "index": 0,
            "title": "真实吐槽角度",
            "snapshot": _opp(),
        }
    session_store.patch_session(
        sid,
        {
            "research_brief": _brief(),
            "stage": "opportunities",
            "append_run_id": rid,
            "material_refs": {
                "run_id": rid,
                "note_ids": ["cccccccccccccccccccccccc"],
            },
            "opportunity_preview_id": pid,
            "selected_opportunity": sel,
        },
    )

    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # 批次 4 加了「当前任务创作承诺」门禁、批次 4.5 加了「写稿就绪」门禁
    # ⇒ 会话必须具备四样才能走到被测逻辑（快照捕获 / 过期保持 / 非法不替换）。
    # ⚠️ 用**生产代码的构造器**，避免手写字段名与真实结构漂移。
    task_id = "task_test_snapshot"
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
    session_store.save_session(rec)
    return sid, rid, pid


def _mock_pipeline(monkeypatch, captured):
    from app.models.schemas import AnalyzeResponse, TitleFeatureStats

    class FakeAmmo:
        prompt_block = ""
        content_material_block = ""
        audience_insight_block = ""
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
        "app.services.debug_artifacts.new_run_id", lambda *a, **k: "agent_snap_test"
    )

    from app.models.schemas import (
        ContentGenerateResponse,
        ContentItem,
        TopicGenerateResponse,
        TopicItem,
    )

    def fake_topics(req):
        captured["task_context"] = req.task_context
        return TopicGenerateResponse(
            topics=[TopicItem(title="选题1", reason="r")]
        )

    def fake_contents(req):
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


def test_handoff_captures_snapshot_when_preview_live(session_root):
    sid, _, pid = _seed_run_and_session(
        selected={"preview_id": "will-fill", "index": 0, "title": "真实吐槽角度"},
        with_live_preview=True,
        expire_preview=False,
    )
    # session without snapshot — create should pull from live preview
    session_store.patch_session(
        sid,
        {
            "selected_opportunity": {
                "preview_id": pid,
                "index": 0,
                "title": "真实吐槽角度",
            }
        },
    )
    handoff = handoff_store.create_handoff_from_session(sid, constraints="少写方法论")
    assert handoff["opportunity_snapshot_status"] == "ok"
    snap = (handoff["selected_opportunity"] or {}).get("snapshot")
    assert snap and snap["title"] == "真实吐槽角度"
    assert snap["audience_need"]
    assert snap["novelty"]
    assert isinstance(snap.get("evidence"), list)


def test_handoff_keeps_snapshot_when_preview_expired(session_root):
    snap = _opp(title="已确认不会改")
    sid, _, pid = _seed_run_and_session(
        selected={
            "preview_id": pid if False else "x",
            "index": 0,
            "title": "已确认不会改",
            "snapshot": snap,
        },
        with_live_preview=True,
        expire_preview=True,
    )
    # fix preview_id to expired one
    session_store.patch_session(
        sid,
        {
            "selected_opportunity": {
                "preview_id": pid,
                "index": 0,
                "title": "已确认不会改",
                "snapshot": snap,
            }
        },
    )
    # expire already set in seed — recreate with correct pid
    sid2, _, pid2 = _seed_run_and_session(
        selected={
            "preview_id": "temp",
            "index": 0,
            "title": "已确认不会改",
            "snapshot": snap,
        },
        expire_preview=True,
    )
    session_store.patch_session(
        sid2,
        {
            "selected_opportunity": {
                "preview_id": pid2,
                "index": 0,
                "title": "已确认不会改",
                "snapshot": snap,
            }
        },
    )
    handoff = handoff_store.create_handoff_from_session(sid2)
    assert handoff["opportunity_snapshot_status"] == "ok"
    assert handoff["selected_opportunity"]["snapshot"]["title"] == "已确认不会改"
    # live lookup would fail
    from app.services.opportunity_preview_store import get_selected_opportunity

    assert get_selected_opportunity(pid2, 0) is None


def test_writer_uses_snapshot_not_expired_preview(session_root, monkeypatch):
    captured = {}
    _mock_pipeline(monkeypatch, captured)
    # ensure get_selected_opportunity would fail if called
    def boom(*a, **k):
        raise AssertionError("must not read preview store when snapshot present")

    monkeypatch.setattr(
        "app.services.opportunity_preview_store.get_selected_opportunity", boom
    )

    snap = OpportunityCandidate.model_validate(_opp(title="快照方向"))
    expected_block = format_selected_opportunity_block(snap.model_dump())
    assert "快照方向" in expected_block

    asyncio.run(
        ag.run_agent_pipeline(
            AgentRunRequest(
                material_source="theme_only",
                research_subject="职场试用期",
                task_goal="写一篇",
                topic_count=1,
                content_count_per_topic=1,
                selected_opportunity_snapshot=snap,
                # 即使带过期 preview id，也应走快照且不查 store
                opportunity_preview_id="deadpreview",
                selected_opportunity_index=0,
            )
        )
    )
    ctx = captured.get("task_context") or ""
    assert "【用户选中的内容机会】" in ctx
    assert "快照方向" in ctx
    assert "受众需求" in ctx
    stage0 = (captured.get("stages") or {}).get("00_input_notes") or {}
    assert stage0.get("opportunity_source") == "handoff_snapshot"
    assert stage0.get("selected_title") == "快照方向"


def test_writer_legacy_preview_path_still_works(session_root, monkeypatch):
    captured = {}
    _mock_pipeline(monkeypatch, captured)
    now = datetime.now(timezone.utc)
    pid = "legacyprev" + "a" * 8
    save_opportunity_preview(
        {
            "preview_id": pid,
            "created_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(hours=2)).isoformat(timespec="seconds"),
            "opportunities": [_opp(title="旧预览方向")],
            "limitations": [],
            "observed_facts": [],
            "degraded": [],
        }
    )
    asyncio.run(
        ag.run_agent_pipeline(
            AgentRunRequest(
                material_source="theme_only",
                research_subject="s",
                task_goal="g",
                topic_count=1,
                content_count_per_topic=1,
                opportunity_preview_id=pid,
                selected_opportunity_index=0,
            )
        )
    )
    assert "旧预览方向" in (captured.get("task_context") or "")
    stage0 = (captured.get("stages") or {}).get("00_input_notes") or {}
    assert stage0.get("opportunity_source") == "preview_store"


def test_legacy_handoff_without_snapshot_status_missing(session_root):
    sid, _, pid = _seed_run_and_session(
        selected={"preview_id": pid if False else "x", "index": 0, "title": "仅标题"},
        with_live_preview=True,
        expire_preview=True,
    )
    sid2, _, pid2 = _seed_run_and_session(
        selected={"preview_id": "t", "index": 0, "title": "仅标题"},
        expire_preview=True,
    )
    session_store.patch_session(
        sid2,
        {
            "selected_opportunity": {
                "preview_id": pid2,
                "index": 0,
                "title": "仅标题",
                # no snapshot
            }
        },
    )
    handoff = handoff_store.create_handoff_from_session(sid2)
    assert handoff["opportunity_snapshot_status"] == "missing"
    assert (handoff.get("selected_opportunity") or {}).get("snapshot") in (None, {})


def test_invalid_snapshot_not_silently_replaced(session_root):
    sid, _, pid = _seed_run_and_session(
        selected={
            "preview_id": pid if False else "x",
            "index": 0,
            "title": "标题还在",
            "snapshot": {"title": "", "audience_need": "无标题非法"},
        },
        expire_preview=True,
    )
    # rebuild clean
    sid2, _, pid2 = _seed_run_and_session(
        selected={
            "preview_id": "t",
            "index": 0,
            "title": "标题还在",
            "snapshot": {"title": "", "audience_need": "x"},
        },
        expire_preview=True,
    )
    session_store.patch_session(
        sid2,
        {
            "selected_opportunity": {
                "preview_id": pid2,
                "index": 0,
                "title": "标题还在",
                "snapshot": {"title": "", "audience_need": "x"},
            }
        },
    )
    handoff = handoff_store.create_handoff_from_session(sid2)
    # expired preview + empty title snapshot → missing/invalid, no substitute live opp
    assert handoff["opportunity_snapshot_status"] in ("missing", "invalid")
    snap = (handoff.get("selected_opportunity") or {}).get("snapshot")
    assert not snap


def test_writer_rejects_empty_snapshot_title(monkeypatch):
    captured = {}
    _mock_pipeline(monkeypatch, captured)
    with pytest.raises(ValueError, match="缺少 title"):
        asyncio.run(
            ag.run_agent_pipeline(
                AgentRunRequest(
                    material_source="theme_only",
                    research_subject="s",
                    task_goal="g",
                    selected_opportunity_snapshot=OpportunityCandidate(
                        title="   ", audience_need="x"
                    ),
                )
            )
        )


def test_api_handoff_includes_snapshot(session_root):
    sid, _, _ = _seed_run_and_session(
        selected={
            "preview_id": "p",
            "index": 0,
            "title": "API快照",
            "snapshot": _opp(title="API快照"),
        },
        with_live_preview=False,
    )
    handoff = handoff_store.create_handoff_from_session(sid)
    client = TestClient(app)
    r = client.get(f"/creation-handoffs/{handoff['handoff_id']}")
    assert r.status_code == 200
    body = r.json()
    sel = body["handoff"]["selected_opportunity"]
    assert sel["snapshot"]["title"] == "API快照"
    assert sel["snapshot"]["audience_need"]
    assert body["handoff"].get("opportunity_snapshot_status") == "ok"
