# -*- coding: utf-8 -*-
"""C1-A：Direct Critic 适配 — 材料组装隔离 + 受保护内容校验（UNIT，不调 LIVE LLM）。"""

from __future__ import annotations

import pytest

from app.services import critic_service as cs
from app.services.critic_service import (
    critic_and_revise,
    format_protected_content_block,
    verify_protected_sentences,
)
from app.services.direct.critic_service import (
    DirectCriticError,
    collect_protected_sentences,
    extract_primary_draft,
    run_direct_critic_on_task,
)
from app.services.direct.task_store import create_task_record, save_task


def test_verify_protected_sentences_ok_and_missing():
    ok = verify_protected_sentences(
        "标题含受保护句：我关掉工作室之后",
        "正文继续。",
        ["我关掉工作室之后"],
    )
    assert ok["ok"] is True
    assert ok["missing"] == []

    bad = verify_protected_sentences(
        "标题被改掉了",
        "正文没有那句了",
        ["我关掉工作室之后"],
    )
    assert bad["ok"] is False
    assert "我关掉工作室之后" in bad["missing"]


def test_format_protected_empty_compatible():
    assert "无受保护内容" in format_protected_content_block([])
    assert "无受保护内容" in format_protected_content_block(None)


def test_collect_protected_from_accepted_and_edit_log():
    conf = {
        "accepted_sentences": ["确认过的亲历句"],
        "resolution_log": [
            {
                "action": "edit",
                "sentence": "旧句",
                "replacement": "用户手改后的句子",
            }
        ],
    }
    got = collect_protected_sentences(
        experience_confirmation=conf,
        creator_experience="",
        draft_title="确认过的亲历句",
        draft_body="用户手改后的句子。其它。",
    )
    assert "确认过的亲历句" in got
    assert "用户手改后的句子" in got


def test_collect_protected_from_creator_experience_overlap():
    exp = "去年我关掉了自己的工作室，有很长一段时间睡到中午。后来朋友让我去店里帮忙。"
    # 明确覆盖句（≥12 字连续子串或整句互含）应保护；整段长文不应因模糊重叠被锁定
    body = (
        "去年我关掉了自己的工作室，有很长一段时间睡到中午。\n\n"
        "白天发呆。后来朋友让我去店里帮忙。还有很多无关共情句。" * 3
    )
    got = collect_protected_sentences(
        experience_confirmation={},
        creator_experience=exp,
        draft_title="低谷期先稳住作息",
        draft_body=body,
    )
    assert any("关掉了自己的工作室" in s for s in got)
    assert all("\n\n" not in s for s in got)
    assert all(len(s) <= 160 for s in got)
    # 仅共情、无明确经历覆盖的短句不应因 4 字滑窗被保护
    fuzzy_only = collect_protected_sentences(
        experience_confirmation={},
        creator_experience="我曾经也很焦虑。",
        draft_title="标题",
        draft_body="很多人都会焦虑，但这不等于你的亲历。",
    )
    assert fuzzy_only == []


def test_critic_protection_blocks_adopted_ready(monkeypatch):
    def fake_critic(kw):
        return {
            "overall": "revise",
            "summary": "需改",
            "issues": [
                {
                    "quote": "根据评论区",
                    "issue_type": "stiff_citation",
                    "severity": "must_fix",
                    "reason": "硬引用",
                    "material_support": "无",
                    "suggested_fix": "改掉",
                }
            ],
        }

    def fake_revise(kw):
        # 故意丢掉受保护句
        return {
            "title": "全新标题不含保护句",
            "body": "全新正文",
            "accepted_issue_quotes": ["根据评论区"],
            "rejected_issue_quotes": [],
            "change_summary": "改了",
        }

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = critic_and_revise(
        draft_title="保留：我关掉工作室之后",
        draft_body="根据评论区大家都很惨。",
        protected_sentences=["我关掉工作室之后"],
    )
    assert out["protection_violated"] is True
    assert out["adopted_ready"] is False
    assert out["draft_a"]["title"] == "保留：我关掉工作室之后"
    assert "我关掉工作室之后" not in out["draft_b"]["title"]


def test_module2_path_still_works_without_protected(monkeypatch):
    def fake_pass(kw):
        assert "protected_content_block" in kw
        assert "无受保护内容" in kw["protected_content_block"]
        return {"overall": "pass", "summary": "过", "issues": []}

    monkeypatch.setattr(cs, "run_critic_pass", fake_pass)
    out = critic_and_revise(draft_title="标题", draft_body="正文觉得可以。")
    assert out["review_status"] == "PASS"
    assert out["adopted_ready"] is False
    assert out["protection_violated"] is False


def test_extract_primary_draft():
    wr = {
        "results": [
            {
                "topic": {"title": "话题", "reason": "理由"},
                "contents": [{"title": "稿题", "body": "正文一段"}],
            }
        ]
    }
    d = extract_primary_draft(wr)
    assert d["title"] == "稿题"
    assert d["body"] == "正文一段"


def test_run_direct_rejects_unknown_task():
    with pytest.raises(DirectCriticError) as ei:
        run_direct_critic_on_task("dt_does_not_exist_c1")
    assert ei.value.code == "task_not_found"


def test_run_direct_uses_bound_run_only(tmp_path, monkeypatch):
    """组装时必须走 load_task_bound_items；禁止读其它 run。"""
    from app.services.direct import critic_service as dcs
    from app.services.direct import task_store as store

    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr(store, "TASKS_DIR", d)

    rec = create_task_record(subject="主题", user_goal="目标")
    rec["stage"] = "done"
    rec["run_id"] = "run_bound_only"
    rec["writer_result"] = {
        "results": [
            {"topic": {"title": "t", "reason": "r"}, "contents": [{"title": "t", "body": "b"}]}
        ],
        "audience_insights": "saved",
    }
    rec["angle_snapshot"] = {
        "title": "选题",
        "angle": "角度",
        "opportunity": {"title": "选题", "evidence": []},
    }
    save_task(rec)

    calls = {"n": 0, "insights": ""}

    def fake_load(task_rec):
        calls["n"] += 1
        assert task_rec.get("run_id") == "run_bound_only"
        return (
            "run_bound_only",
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

    def fake_critic(**kw):
        calls["insights"] = kw.get("audience_insights") or ""
        return {
            "draft_a": {"title": kw["draft_title"], "body": kw["draft_body"]},
            "draft_b": {"title": kw["draft_title"], "body": kw["draft_body"]},
            "critic": {"overall": "pass", "summary": "ok", "issues": []},
            "revise": {"change_summary": "无", "skipped": True},
            "revised": False,
            "changed": False,
            "adopted_ready": False,
            "review_status": "PASS",
            "protection_check": {"ok": True, "missing": [], "kept": []},
            "protection_violated": False,
        }

    monkeypatch.setattr(dcs, "load_task_bound_items", fake_load)
    monkeypatch.setattr(dcs, "build_writing_ammo", fake_ammo)
    monkeypatch.setattr(dcs, "critic_and_revise", fake_critic)

    out = run_direct_critic_on_task(rec["task_id"])
    assert calls["n"] == 1
    assert out["run_id"] == "run_bound_only"
    assert out["run_id_match"] is True
    assert "ammo块" in calls["insights"]
