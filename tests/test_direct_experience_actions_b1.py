# -*- coding: utf-8 -*-
"""B.1 经历确认交互：confirm/edit/delete + 持久化 + 隔离（UNIT/API）。"""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.direct import writer_service as dws
from app.services.direct.task_store import create_task_record, load_task, save_task
from app.services.experience_confirmation import (
    apply_sentence_change_to_writer_result,
    build_experience_confirmation,
)


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


def _sample_writer_result(title: str, body: str) -> dict:
    return {
        "analysis_summary": "t",
        "results": [
            {
                "topic": {"title": title, "reason": "r"},
                "contents": [
                    {
                        "title": title,
                        "body": body,
                        "hashtags": ["#a"],
                        "cta": "说说看",
                    }
                ],
            }
        ],
    }


def _seed_done_task(*, title: str, body: str, creator_experience: str = "") -> dict:
    rec = create_task_record(subject="职场", user_goal="共鸣")
    wr = _sample_writer_result(title, body)
    conf = build_experience_confirmation(wr, creator_experience=creator_experience)
    rec["stage"] = "done"
    rec["run_id"] = "run_seed_1"
    rec["writer_result"] = wr
    rec["writer_status"] = "succeeded"
    rec["creator_experience"] = creator_experience
    rec["experience_confirmation"] = conf
    save_task(rec)
    return rec


def test_confirm_keeps_sentence_and_clears_hint(tasks_dir):
    title = "试用期第三周，我在厕所隔间里把辞职信打了又删"
    body = "你有没有过那种时刻？我觉得可以先做三件小事。"
    rec = _seed_done_task(title=title, body=body)
    assert rec["experience_confirmation"]["needs_confirmation"] is True

    out = dws.apply_experience_actions(
        rec["task_id"],
        [{"sentence": title, "action": "confirm"}],
    )
    assert out["experience_confirmation"]["needs_confirmation"] is False
    assert title in out["writer_result"]["results"][0]["contents"][0]["title"]
    assert title in (out["experience_confirmation"].get("accepted_sentences") or [])

    again = load_task(rec["task_id"])
    assert again["experience_confirmation"]["needs_confirmation"] is False
    assert again["writer_result"]["results"][0]["contents"][0]["title"] == title


def test_edit_updates_body_and_rescans(tasks_dir):
    title = "试用期第三周，我在厕所隔间里把辞职信打了又删"
    body = "你有没有过那种时刻？"
    rec = _seed_done_task(title=title, body=body)
    new_title = "试用期崩溃时，很多人会躲起来把辞职念头删掉又捡起来"

    out = dws.apply_experience_actions(
        rec["task_id"],
        [{"sentence": title, "action": "edit", "replacement": new_title}],
    )
    c0 = out["writer_result"]["results"][0]["contents"][0]
    assert c0["title"] == new_title
    assert title not in c0["title"]
    # 改写后不应再触发同类提示
    assert out["experience_confirmation"]["needs_confirmation"] is False


def test_delete_removes_sentence(tasks_dir):
    title = "普通标题不触发"
    claim = "去年我关掉工作室，整个人像被抽了电。"
    body = f"{claim}\n我觉得可以先把起床时间钉住。"
    rec = _seed_done_task(title=title, body=body)
    pending = rec["experience_confirmation"]["sentences"]
    assert any("关掉工作室" in s for s in pending)
    target = next(s for s in pending if "关掉工作室" in s)

    out = dws.apply_experience_actions(
        rec["task_id"],
        [{"sentence": target, "action": "delete"}],
    )
    body2 = out["writer_result"]["results"][0]["contents"][0]["body"]
    assert "关掉工作室" not in body2
    assert "我觉得可以先把起床时间钉住" in body2
    assert out["experience_confirmation"]["needs_confirmation"] is False


def test_multi_pending_partial_process_keeps_others(tasks_dir):
    # 构造两句待确认：标题厕所辞职信 + 正文关掉工作室
    title = "试用期第三周，我在厕所隔间里把辞职信打了又删"
    claim2 = "去年我关掉工作室，整个人像被抽了电。"
    body = f"{claim2}\n你有没有过那种时刻？"
    rec = _seed_done_task(title=title, body=body)
    pending = list(rec["experience_confirmation"]["sentences"])
    assert len(pending) >= 2

    first = pending[0]
    out = dws.apply_experience_actions(
        rec["task_id"],
        [{"sentence": first, "action": "confirm"}],
    )
    left = out["experience_confirmation"]["sentences"]
    assert out["experience_confirmation"]["needs_confirmation"] is True
    assert first not in left
    assert len(left) >= 1


def test_save_failure_does_not_overwrite(tasks_dir, monkeypatch):
    title = "试用期第三周，我在厕所隔间里把辞职信打了又删"
    rec = _seed_done_task(title=title, body="你有没有过？")
    before = copy.deepcopy(load_task(rec["task_id"]))

    def boom(_):
        raise OSError("disk full")

    monkeypatch.setattr(dws, "save_task", boom)
    with pytest.raises(dws.DirectWriterError) as ei:
        dws.apply_experience_actions(
            rec["task_id"],
            [{"sentence": title, "action": "confirm"}],
        )
    assert ei.value.code == "save_failed"
    after = load_task(rec["task_id"])
    assert after["writer_result"] == before["writer_result"]
    assert after["experience_confirmation"]["needs_confirmation"] is True


def test_task_isolation(tasks_dir):
    title = "试用期第三周，我在厕所隔间里把辞职信打了又删"
    a = _seed_done_task(title=title, body="A")
    b = _seed_done_task(title=title, body="B 保留句")
    dws.apply_experience_actions(
        a["task_id"],
        [{"sentence": title, "action": "edit", "replacement": "改成共情提问：你有没有过崩溃瞬间？"}],
    )
    bb = load_task(b["task_id"])
    assert bb["writer_result"]["results"][0]["contents"][0]["body"] == "B 保留句"
    assert bb["writer_result"]["results"][0]["contents"][0]["title"] == title


def test_api_experience_actions_and_refresh(tasks_dir):
    client = TestClient(app)
    title = "试用期第三周，我在厕所隔间里把辞职信打了又删"
    rec = _seed_done_task(title=title, body="你有没有过？")
    tid = rec["task_id"]

    r = client.post(
        f"/direct/tasks/{tid}/experience-actions",
        json={
            "actions": [
                {
                    "sentence": title,
                    "action": "edit",
                    "replacement": "试用期最拧巴的瞬间，往往不是当场吵架，而是一个人把离职念头按下又抬起",
                }
            ]
        },
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["experience_confirmation"]["needs_confirmation"] is False
    assert "厕所" not in data["writer_result"]["results"][0]["contents"][0]["title"]

    r2 = client.get(f"/direct/tasks/{tid}/write-result")
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2["writer_result"]["results"][0]["contents"][0]["title"] == data[
        "writer_result"
    ]["results"][0]["contents"][0]["title"]
    assert data2["experience_confirmation"]["needs_confirmation"] is False


def test_reject_non_pending_sentence(tasks_dir):
    rec = _seed_done_task(
        title="试用期第三周，我在厕所隔间里把辞职信打了又删",
        body="你有没有过？",
    )
    with pytest.raises(dws.DirectWriterError) as ei:
        dws.apply_experience_actions(
            rec["task_id"],
            [{"sentence": "这句根本不在待确认列表", "action": "delete"}],
        )
    assert ei.value.code == "sentence_not_pending"


def test_replace_helper():
    wr = _sample_writer_result(
        "试用期第三周，我在厕所隔间里把辞职信打了又删",
        "正文不动。",
    )
    out = apply_sentence_change_to_writer_result(
        wr,
        old_sentence="试用期第三周，我在厕所隔间里把辞职信打了又删",
        new_sentence="改写后的标题",
    )
    assert out["results"][0]["contents"][0]["title"] == "改写后的标题"
    assert out["results"][0]["topic"]["title"] == "改写后的标题"
