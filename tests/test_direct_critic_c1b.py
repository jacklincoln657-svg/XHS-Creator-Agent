# -*- coding: utf-8 -*-
"""C1-B：Critic 持久化 / 采用 / B.1 映射 / 保护收紧（UNIT/API，默认不调 LIVE LLM）。"""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import critic_service as cs
from app.services.direct import critic_service as dcs
from app.services.direct.critic_service import (
    adopt_direct_critic_draft,
    collect_protected_sentences,
    keep_direct_critic_draft,
    remap_accepted_after_adopt,
    run_direct_critic_on_task,
)
from app.services.direct.task_store import create_task_record, load_task, save_task
from app.services.experience_confirmation import build_experience_confirmation


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


def _wr(title: str, body: str) -> dict:
    return {
        "analysis_summary": "t",
        "audience_insights": "ammo",
        "results": [
            {
                "topic": {"title": title, "reason": "r"},
                "contents": [{"title": title, "body": body, "hashtags": ["#a"], "cta": "x"}],
            }
        ],
    }


def _seed_task(**kwargs) -> dict:
    rec = create_task_record(subject="主题", user_goal="目标")
    title = kwargs.get("title", "标题")
    body = kwargs.get("body", "正文。")
    wr = _wr(title, body)
    conf = build_experience_confirmation(
        wr,
        creator_experience=kwargs.get("creator_experience", ""),
        accepted_sentences=kwargs.get("accepted_sentences"),
        resolution_log=kwargs.get("resolution_log"),
    )
    rec["stage"] = "done"
    rec["run_id"] = "run_c1b_seed"
    rec["writer_result"] = wr
    rec["writer_status"] = "succeeded"
    rec["creator_experience"] = kwargs.get("creator_experience", "")
    rec["experience_confirmation"] = conf
    rec["angle_snapshot"] = {
        "title": title,
        "angle": "角度",
        "opportunity": {"title": title, "evidence": [{"text": "证据一句", "kind": "body"}]},
        "writer_opportunity_block": "机会块",
    }
    rec["research_snapshot"] = {"narrative": "研究发现摘要"}
    save_task(rec)
    return rec


def test_protect_does_not_lock_whole_body():
    exp = "去年我关掉了自己的工作室，有很长一段时间睡到中午。"
    body = (
        "去年关掉工作室之后，我有很长一段时间睡到中午才醒。白天坐在那儿发呆。\n\n"
        "后来朋友让我去他店里帮忙。头一周很痛苦。\n\n"
        "可以先试试只做一件最小的事：把起床时间固定下来。"
    )
    got = collect_protected_sentences(
        experience_confirmation={},
        creator_experience=exp,
        draft_title="关掉工作室后我睡到中午",
        draft_body=body,
    )
    assert not any(len(s) > 160 for s in got)
    assert not any("\n\n" in s for s in got)
    # 不应把整篇正文锁进保护列表
    assert body not in got


def test_protect_keeps_accepted_and_edit():
    got = collect_protected_sentences(
        experience_confirmation={
            "accepted_sentences": ["我确认过的短句"],
            "resolution_log": [{"action": "edit", "replacement": "手改后的短句"}],
        },
        creator_experience="",
        draft_title="我确认过的短句",
        draft_body="手改后的短句。其它。",
    )
    assert "我确认过的短句" in got
    assert "手改后的短句" in got


def test_remap_drops_changed_accepted():
    new_wr = _wr("新标题", "新正文没有旧句。")
    conf = remap_accepted_after_adopt(
        previous_confirmation={
            "accepted_sentences": ["旧确认句必须在"],
            "resolution_log": [{"action": "confirm", "sentence": "旧确认句必须在"}],
        },
        new_title="新标题",
        new_body="新正文没有旧句。",
        creator_experience="",
        new_writer_result=new_wr,
    )
    assert "旧确认句必须在" not in (conf.get("accepted_sentences") or [])


def test_remap_keeps_unchanged_accepted():
    body = "旧确认句必须在。其余正文。"
    new_wr = _wr("题", body)
    conf = remap_accepted_after_adopt(
        previous_confirmation={
            "accepted_sentences": ["旧确认句必须在"],
            "resolution_log": [{"action": "confirm", "sentence": "旧确认句必须在"}],
        },
        new_title="题",
        new_body=body,
        creator_experience="",
        new_writer_result=new_wr,
    )
    assert "旧确认句必须在" in (conf.get("accepted_sentences") or [])


def test_persist_keep_adopt_flow(tasks_dir, monkeypatch):
    rec = _seed_task(title="原稿标题", body="原稿正文根据评论区。")

    def fake_load(task_rec):
        return (
            "run_c1b_seed",
            [{"title": "n", "content": "c", "likes": 1, "favorites": 0, "comments": 0, "tags": []}],
            {},
        )

    def fake_ammo(*_a, **_k):
        return type("P", (), {"prompt_block": "材料线索", "degraded": []})()

    def fake_critic(**kw):
        return {
            "draft_a": {"title": kw["draft_title"], "body": kw["draft_body"]},
            "draft_b": {"title": "修订标题", "body": "修订正文去掉硬引用。"},
            "critic": {
                "overall": "revise",
                "summary": "有硬引用",
                "issues": [
                    {
                        "quote": "根据评论区",
                        "issue_type": "stiff_citation",
                        "severity": "must_fix",
                        "reason": "硬",
                        "material_support": "无",
                        "suggested_fix": "删",
                    }
                ],
            },
            "revise": {"change_summary": "改了", "skipped": False},
            "revised": True,
            "changed": True,
            "adopted_ready": True,
            "review_status": "REVISED",
            "protection_check": {"ok": True, "missing": [], "kept": []},
            "protection_violated": False,
            "protected_sentences": [],
        }

    monkeypatch.setattr(dcs, "load_task_bound_items", fake_load)
    monkeypatch.setattr(dcs, "build_writing_ammo", fake_ammo)
    monkeypatch.setattr(dcs, "critic_and_revise", fake_critic)

    out = run_direct_critic_on_task(rec["task_id"], persist=True)
    assert out["persisted"] is True
    again = load_task(rec["task_id"])
    assert again["critic_status"] == "ready"
    assert again["writer_result"]["results"][0]["contents"][0]["title"] == "原稿标题"
    assert isinstance(again.get("writer_result_pre_critic"), dict)

    # keep
    keep_direct_critic_draft(rec["task_id"])
    kept = load_task(rec["task_id"])
    assert kept["critic_decision"] == "keep_a"
    assert kept["writer_result"]["results"][0]["contents"][0]["title"] == "原稿标题"

    # re-seed critic ready for adopt
    kept["critic_status"] = "ready"
    kept["critic_decision"] = None
    kept["critic_result"]["adopted_ready"] = True
    kept["critic_result"]["changed"] = True
    kept["critic_result"]["protection_violated"] = False
    kept["critic_result"]["draft_b"] = {"title": "修订标题", "body": "修订正文去掉硬引用。"}
    save_task(kept)

    adopted = adopt_direct_critic_draft(rec["task_id"])
    assert adopted["critic_decision"] == "adopt_b"
    cur = load_task(rec["task_id"])
    # 标题不可改写：确认选题的标题必须原样保留，修订只改正文。
    assert cur["writer_result"]["results"][0]["contents"][0]["title"] == "原稿标题"
    assert cur["writer_result"]["results"][0]["contents"][0]["body"] == "修订正文去掉硬引用。"
    assert cur["writer_result_pre_critic"]["results"][0]["contents"][0]["title"] == "原稿标题"


def test_adopt_rejects_protection_fail(tasks_dir):
    rec = _seed_task(title="原稿", body="正文")
    rec["critic_status"] = "ready"
    rec["writer_result_pre_critic"] = copy.deepcopy(rec["writer_result"])
    rec["critic_result"] = {
        "draft_a": {"title": "原稿", "body": "正文"},
        "draft_b": {"title": "新", "body": "新"},
        "changed": True,
        "adopted_ready": True,
        "protection_violated": False,
        "protected_sentences": ["必须保留的保护句"],
    }
    save_task(rec)
    with pytest.raises(dcs.DirectCriticError) as ei:
        adopt_direct_critic_draft(rec["task_id"])
    assert ei.value.code == "protection_failed"
    assert load_task(rec["task_id"])["writer_result"]["results"][0]["contents"][0]["title"] == "原稿"


def test_adopt_save_failure_does_not_mark_adopted(tasks_dir, monkeypatch):
    rec = _seed_task(title="原稿", body="正文")
    rec["critic_status"] = "ready"
    rec["writer_result_pre_critic"] = copy.deepcopy(rec["writer_result"])
    rec["critic_result"] = {
        "draft_a": {"title": "原稿", "body": "正文"},
        "draft_b": {"title": "新标题", "body": "新正文"},
        "changed": True,
        "adopted_ready": True,
        "protection_violated": False,
        "protected_sentences": [],
    }
    save_task(rec)

    def boom(_):
        raise OSError("disk full")

    monkeypatch.setattr(dcs, "save_task", boom)
    with pytest.raises(dcs.DirectCriticError) as ei:
        adopt_direct_critic_draft(rec["task_id"])
    assert ei.value.code == "save_failed"
    # 磁盘上仍是旧状态（save 被拦）
    monkeypatch.setattr(dcs, "save_task", save_task)
    cur = load_task(rec["task_id"])
    assert cur["critic_status"] == "ready"
    assert cur["writer_result"]["results"][0]["contents"][0]["title"] == "原稿"


def test_api_critic_endpoints(tasks_dir, monkeypatch):
    client = TestClient(app)
    rec = _seed_task(title="API原稿", body="API正文")

    monkeypatch.setattr(
        dcs,
        "load_task_bound_items",
        lambda *_a, **_k: (
            "run_c1b_seed",
            [{"title": "n", "content": "c", "likes": 0, "favorites": 0, "comments": 0, "tags": []}],
            {},
        ),
    )
    monkeypatch.setattr(
        dcs,
        "build_writing_ammo",
        lambda *_a, **_k: type("P", (), {"prompt_block": "材料", "degraded": []})(),
    )
    monkeypatch.setattr(
        dcs,
        "critic_and_revise",
        lambda **kw: {
            "draft_a": {"title": kw["draft_title"], "body": kw["draft_body"]},
            "draft_b": {"title": kw["draft_title"], "body": kw["draft_body"]},
            "critic": {"overall": "pass", "summary": "过", "issues": []},
            "revise": {"change_summary": "无", "skipped": True},
            "revised": False,
            "changed": False,
            "adopted_ready": False,
            "review_status": "PASS",
            "protection_check": {"ok": True, "missing": [], "kept": []},
            "protection_violated": False,
            "protected_sentences": [],
        },
    )

    r = client.post(f"/direct/tasks/{rec['task_id']}/critic-revise", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["critic_status"] in ("ready", "blocked")
    assert data["critic_result"]["changed"] is False

    r2 = client.get(f"/direct/tasks/{rec['task_id']}/critic-result")
    assert r2.status_code == 200
    assert r2.json()["critic_result"] is not None

    r3 = client.post(f"/direct/tasks/{rec['task_id']}/critic-keep")
    assert r3.status_code == 200
    assert r3.json()["critic_decision"] == "keep_a"


def test_cross_task_cannot_adopt_other(tasks_dir):
    a = _seed_task(title="A", body="a")
    b = _seed_task(title="B", body="b")
    a["critic_result"] = {
        "draft_a": {"title": "A", "body": "a"},
        "draft_b": {"title": "A2", "body": "a2"},
        "changed": True,
        "adopted_ready": True,
        "protection_violated": False,
        "protected_sentences": [],
    }
    a["critic_status"] = "ready"
    save_task(a)
    # 对 B 采用应失败（无结果）
    with pytest.raises(dcs.DirectCriticError) as ei:
        adopt_direct_critic_draft(b["task_id"])
    assert ei.value.code == "no_critic_result"
    assert load_task(b["task_id"])["writer_result"]["results"][0]["contents"][0]["title"] == "B"
