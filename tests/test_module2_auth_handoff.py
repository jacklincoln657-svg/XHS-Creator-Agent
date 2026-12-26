# -*- coding: utf-8 -*-
"""模块二：session/handoff 经历授权接线（无 LIVE_LLM）。"""

from __future__ import annotations

from app.services.research import handoff_store, session_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task


def test_session_defaults_allow_fictional_true(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    session_store.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

    rec = session_store.create_session(user_goal_raw="试用期共鸣")
    assert rec["allow_fictional_experience"] is True
    assert rec["creator_experience"] == ""

    loaded = session_store.load_session(rec["research_session_id"])
    assert loaded["allow_fictional_experience"] is True


def test_session_patch_auth_and_experience(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    session_store.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

    rec = session_store.create_session(user_goal_raw="合租避雷")
    sid = rec["research_session_id"]
    patched = session_store.patch_session(
        sid,
        {
            "allow_fictional_experience": False,
            "creator_experience": "我去年合租踩过坑，押金拖了两个月才退。",
        },
    )
    assert patched["allow_fictional_experience"] is False
    assert "押金" in patched["creator_experience"]


def test_handoff_copies_auth_from_session(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", tmp_path / "handoffs")
    session_store.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    handoff_store.HANDOFFS_DIR.mkdir(parents=True, exist_ok=True)

    rec = session_store.create_session(user_goal_raw="职场试用期")
    sid = rec["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": {
                "subject": "试用期",
                "task_goal": "共鸣向分享",
                "content_angle": "第三个月",
                "audience": "大学生女性",
            },
            "allow_fictional_experience": False,
            "creator_experience": "试用期第三个月我差点提离职",
            "material_refs": {
                "run_id": None,
                "run_ids": [],
                "note_ids": ["n1"],
                "notes": [{"note_id": "n1", "title": "样本", "role": "writing"}],
            },
        },
    )

    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # ⚠️ 本测试测的是「Handoff 复制授权字段」⇒ 必须先过
    #    「当前任务创作承诺」门禁才能走到被测逻辑。
    # ⚠️ 用**生产代码的构造器**，避免手写字段名与真实结构漂移。
    task_id = "task_test_module2_auth"
    direction = "试用期共鸣"
    srec = session_store.load_session(sid)
    srec["research_task_id"] = task_id
    srec["research_authorization"] = research_authorization.build_authorization(
        granted=True,
        task_id=task_id,
        run_id="",
        material_mode="reuse",
        source="test",
    )
    srec["intent_pack"] = bind_creation_commit_task(
        {"confirmed_title": direction, "confirmed_angle": "共鸣向分享"},
        task_id=task_id,
        fresh=True,
    )
    srec["deep_dive"] = {"direction": direction, "task_id": task_id}
    srec["selected_opportunity"] = {
        "preview_id": None,
        "index": 0,
        "title": direction,
        "snapshot": {"title": direction, "summary": "快照"},
    }
    session_store.save_session(srec)

    # resolve_evidence_items 可能因无真实 run 失败；handoff 仍应落盘授权字段
    handoff = handoff_store.create_handoff_from_session(sid)
    assert handoff["allow_fictional_experience"] is False
    assert "提离职" in handoff["creator_experience"]

    # 创建请求覆盖优先于 session
    handoff2 = handoff_store.create_handoff_from_session(
        sid,
        allow_fictional_experience=True,
        creator_experience="另写一段真实经历：早九晚六把作息钉住",
    )
    assert handoff2["allow_fictional_experience"] is True
    assert "早九晚六" in handoff2["creator_experience"]
