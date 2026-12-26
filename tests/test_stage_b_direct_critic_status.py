# -*- coding: utf-8 -*-
"""阶段 B：Direct Critic 状态机（strategy_review）与策略参照接线（UNIT，不调 LIVE LLM）。"""

from __future__ import annotations

import pytest

from app.services import critic_service as cs
from app.services.direct import critic_service as dcs
from app.services.direct.task_store import create_task_record, load_task, save_task
from app.services.review_contract import STATUS_NEEDS_STRATEGY_REVIEW


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


def _strategy(genre="测评", stance="分析者", fp="optional"):
    return {
        "genre": genre,
        "stance": stance,
        "structure": "结论→拆解→适配判断",
        "first_person_policy": fp,
        "reasoning": {
            "task_goal": "帮犹豫玩家判断",
            "audience_need": "可对号入座",
            "material_basis": ["三部曲对比帖评论"],
        },
        "uncertainties": ["创作者无真实游玩经历，不能写亲历通关体验"],
    }


def _seed_task(tasks_dir, *, with_strategy=True, fp="optional"):
    rec = create_task_record(subject="小小梦魇2", user_goal="整理评价要点")
    rec["stage"] = "done"
    rec["run_id"] = "run_stub"
    rec["writer_status"] = "succeeded"
    rec["writer_result"] = {
        "results": [
            {
                "topic": {"title": "话题", "reason": "理由"},
                "contents": [{"title": "稿题", "body": "正文一段"}],
            }
        ]
    }
    if with_strategy:
        rec["writer_input_trace"] = {
            "expression_strategy": {
                "status": "ok",
                "strategy": _strategy(fp=fp),
                "input_snapshot": {"has_creator_experience": False},
                "writer_run_id": "direct_writer_20261102_000000_abcdef",
                "research_run_id": "run_stub",
            }
        }
    save_task(rec)
    return rec


def _install_strategy_error(monkeypatch):
    calls = {"revise": 0}

    def fake_load(task_rec):
        return (
            task_rec.get("run_id") or "run_stub",
            [
                {
                    "title": "笔记A",
                    "content": "内容",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
            {},
        )

    def fake_ammo(*_a, **_k):
        return type("P", (), {"prompt_block": "ammo块", "degraded": []})()

    def fake_critic(kw):
        return {
            "overall": "revise",
            "summary": "策略层问题",
            "issues": [
                {
                    "quote": "我通关了",
                    "issue_type": "strategy_error",
                    "severity": "must_fix",
                    "reason": "策略要求亲历，但创作者无真实经历",
                    "material_support": "无",
                    "suggested_fix": "重新决策策略",
                }
            ],
        }

    def fake_revise(kw):
        calls["revise"] += 1
        return {
            "title": kw.get("draft_title"),
            "body": kw.get("draft_body"),
            "accepted_issue_quotes": [],
            "rejected_issue_quotes": [],
            "change_summary": "不该被调用",
        }

    monkeypatch.setattr(dcs, "load_task_bound_items", fake_load)
    monkeypatch.setattr(dcs, "build_writing_ammo", fake_ammo)
    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    return calls


def test_strategy_review_status_persisted_and_not_ready(tasks_dir, monkeypatch):
    """ST-1：critic_status 必须是 strategy_review，不能是 ready / blocked。"""
    rec = _seed_task(tasks_dir)
    calls = _install_strategy_error(monkeypatch)

    out = dcs.run_direct_critic_on_task(rec["task_id"], persist=True)

    assert calls["revise"] == 0
    assert out["critic_result"]["review_status"] == STATUS_NEEDS_STRATEGY_REVIEW
    stored = load_task(rec["task_id"])
    assert stored["critic_status"] == "strategy_review"
    assert stored["critic_status"] not in ("ready", "blocked")
    snap = stored["critic_result"]
    assert snap["review_status"] == STATUS_NEEDS_STRATEGY_REVIEW
    assert snap["adopted_ready"] is False
    assert snap["draft_b"] == snap["draft_a"]


def test_strategy_reference_recorded_in_snapshot(tasks_dir, monkeypatch):
    rec = _seed_task(tasks_dir)
    _install_strategy_error(monkeypatch)
    dcs.run_direct_critic_on_task(rec["task_id"], persist=True)
    snap = load_task(rec["task_id"])["critic_result"]
    assert snap["strategy_present"] is True
    assert "文体 genre：测评" in snap["strategy_reference"]
    assert snap["strategy_source"] == "task_writer_run"
    assert snap["effective_tone"] == "测评体，分析者立场"


def test_tone_compat_without_strategy_snapshot(tasks_dir, monkeypatch):
    """TONE-1：历史任务（无策略快照）→ tone 保留原兼容值 真实分享。"""
    rec = _seed_task(tasks_dir, with_strategy=False)
    seen = {}

    def fake_load(task_rec):
        return (
            task_rec.get("run_id") or "run_stub",
            [
                {
                    "title": "笔记A",
                    "content": "内容",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
            {},
        )

    def fake_ammo(*_a, **_k):
        return type("P", (), {"prompt_block": "ammo块", "degraded": []})()

    def fake_critic(kw):
        seen["tone"] = kw.get("tone")
        return {"overall": "pass", "summary": "ok", "issues": []}

    monkeypatch.setattr(dcs, "load_task_bound_items", fake_load)
    monkeypatch.setattr(dcs, "build_writing_ammo", fake_ammo)
    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    out = dcs.run_direct_critic_on_task(rec["task_id"], persist=True)
    assert seen["tone"] == "真实分享"
    snap = load_task(rec["task_id"])["critic_result"]
    assert snap["strategy_present"] is False
    assert snap["effective_tone"] == "真实分享"


def test_strategy_override_injects_reference(tasks_dir, monkeypatch):
    """S2 链路：override 独立注入评审参照，与 writer_run 快照解耦。"""
    rec = _seed_task(tasks_dir, with_strategy=False)
    seen = {}

    def fake_load(task_rec):
        return (
            task_rec.get("run_id") or "run_stub",
            [
                {
                    "title": "笔记A",
                    "content": "内容",
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
            {},
        )

    def fake_ammo(*_a, **_k):
        return type("P", (), {"prompt_block": "ammo块", "degraded": []})()

    def fake_critic(kw):
        seen["ref"] = kw.get("strategy_reference")
        seen["prompt"] = kw.get("_critic_prompt")
        return {"overall": "pass", "summary": "ok", "issues": []}

    monkeypatch.setattr(dcs, "load_task_bound_items", fake_load)
    monkeypatch.setattr(dcs, "build_writing_ammo", fake_ammo)
    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    ov = {
        "strategy": _strategy(genre="测评", stance="分析者"),
        "input_snapshot": {"has_creator_experience": False},
    }
    out = dcs.run_direct_critic_on_task(
        rec["task_id"], persist=True, strategy_override=ov
    )
    assert seen["ref"] and "文体 genre：测评" in seen["ref"]
    assert seen["prompt"] is cs.CRITIC_PROMPT_STRATEGY
    snap = load_task(rec["task_id"])["critic_result"]
    assert snap["strategy_source"] == "override"
    assert snap["effective_tone"] == "测评体，分析者立场"


def test_adopt_rejected_when_strategy_review(tasks_dir, monkeypatch):
    """ST-3：新状态下不允许采用修订稿。"""
    rec = _seed_task(tasks_dir)
    _install_strategy_error(monkeypatch)
    dcs.run_direct_critic_on_task(rec["task_id"], persist=True)
    with pytest.raises(dcs.DirectCriticError) as ei:
        dcs.adopt_direct_critic_draft(rec["task_id"])
    assert ei.value.code == "not_adoptable"


def test_keep_allowed_when_strategy_review(tasks_dir, monkeypatch):
    """ST-4：保留原稿仍允许（不改内容）。"""
    rec = _seed_task(tasks_dir)
    _install_strategy_error(monkeypatch)
    dcs.run_direct_critic_on_task(rec["task_id"], persist=True)
    out = dcs.keep_direct_critic_draft(rec["task_id"])
    assert out["critic_status"] == "kept"
    stored = load_task(rec["task_id"])
    assert stored["critic_status"] == "kept"
    # 原始 review_status 仍在快照内，便于 UI 说明「问题未解决」
    assert stored["critic_result"]["review_status"] == STATUS_NEEDS_STRATEGY_REVIEW
