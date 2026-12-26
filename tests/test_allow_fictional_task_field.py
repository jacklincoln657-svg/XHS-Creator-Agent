# -*- coding: utf-8 -*-
"""任务级 allow_fictional_experience 落盘与对外回传。"""

from app.services.direct.task_store import create_task_record, load_task, save_task
from app.services.direct.task_service import _public_task, create_direct_task


def test_create_task_record_defaults_allow_fictional_true(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.direct.task_store.TASKS_DIR", tmp_path / "direct_tasks"
    )
    rec = create_task_record(subject="试用期共鸣")
    assert rec["allow_fictional_experience"] is True
    loaded = load_task(rec["task_id"])
    assert loaded is not None
    assert loaded["allow_fictional_experience"] is True


def test_create_task_record_can_disable_fictional(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.direct.task_store.TASKS_DIR", tmp_path / "direct_tasks"
    )
    rec = create_task_record(
        subject="试用期共鸣", allow_fictional_experience=False
    )
    assert rec["allow_fictional_experience"] is False
    pub = _public_task(rec)
    assert pub["allow_fictional_experience"] is False


def test_legacy_task_missing_field_public_defaults_true():
    rec = {
        "task_id": "dt_deadbeefdeadbeefdeadbeef",
        "stage": "idle",
        "subject": "x",
        "user_goal": "",
        "content_angle": "",
        "writing_constraints": "",
        "creator_experience": "",
        # 故意缺 allow_fictional_experience
    }
    pub = _public_task(rec)
    assert pub["allow_fictional_experience"] is True


def test_create_direct_task_persists_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.direct.task_store.TASKS_DIR", tmp_path / "direct_tasks"
    )
    pub = create_direct_task(
        subject="合租避雷", allow_fictional_experience=False
    )
    assert pub["allow_fictional_experience"] is False
    loaded = load_task(pub["task_id"])
    assert loaded["allow_fictional_experience"] is False
