"""Critic / Revise：分角、pass 不改、must_fix 才修订、失败保初稿。"""

from __future__ import annotations

from app.services import critic_service as cs


def test_pass_keeps_draft(monkeypatch):
    def fake_critic(_kw):
        return {"overall": "pass", "summary": "无明显问题", "issues": [], "_elapsed_ms": 1}

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    out = cs.critic_and_revise(
        draft_title="原标题",
        draft_body="原正文一段。",
        topic="测",
    )
    assert out["changed"] is False
    assert out["revised"] is False
    assert out["draft_b"]["title"] == "原标题"
    assert out["revise"]["skipped"] is True


def test_must_fix_runs_revise(monkeypatch):
    def fake_critic(_kw):
        return {
            "overall": "revise",
            "summary": "有硬引用",
            "issues": [
                {
                    "quote": "根据评论区反馈",
                    "issue_type": "stiff_citation",
                    "severity": "must_fix",
                    "reason": "汇报腔",
                    "material_support": "无",
                    "suggested_fix": "改成自己的话",
                }
            ],
            "_elapsed_ms": 2,
        }

    def fake_revise(_kw):
        return {
            "title": "新标题",
            "body": "改过的正文。",
            "accepted_issue_quotes": ["根据评论区反馈"],
            "rejected_issue_quotes": [],
            "change_summary": "去掉汇报腔",
            "_elapsed_ms": 3,
        }

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = cs.critic_and_revise(draft_title="原标题", draft_body="根据评论区反馈…", topic="测")
    assert out["revised"] is True
    assert out["changed"] is True
    assert out["adopted_ready"] is True
    assert out["draft_b"]["title"] == "新标题"


def test_optional_only_skips_revise(monkeypatch):
    def fake_critic(_kw):
        return {
            "overall": "revise",
            "summary": "可更好",
            "issues": [
                {
                    "quote": "真的",
                    "issue_type": "style_suggestion",
                    "severity": "optional",
                    "reason": "略平",
                }
            ],
            "_elapsed_ms": 1,
        }

    called = {"revise": False}

    def fake_revise(_kw):
        called["revise"] = True
        return {"title": "x", "body": "y", "change_summary": "不应到这"}

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = cs.critic_and_revise(draft_title="A", draft_body="B", topic="t")
    assert called["revise"] is False
    assert out["changed"] is False
    assert out["draft_b"]["body"] == "B"


def test_build_context_includes_account():
    ctx = cs.build_critic_task_context(
        research_subject="龙珠画风",
        task_goal="写共鸣向分享",
        account_id="dragon_anime_account",
    )
    assert "龙珠" in ctx or "二次元" in ctx
    assert "账号定位" in ctx or "风格与方向参考" in ctx
    assert "你的身份" not in ctx
    assert "下面就是你本人" not in ctx


def test_account_constraint_does_not_force_comparison_contract(monkeypatch):
    """账号禁令里的「对照表」不得被抽成用户交付要求。"""

    def fake_critic(_kw):
        return {"overall": "pass", "summary": "ok", "issues": [], "_elapsed_ms": 1}

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    out = cs.critic_and_revise(
        draft_title="郴州两日",
        draft_body="周末去郴州转了转，山水很舒服。",
        research_subject="郴州旅游",
        task_goal="分享类",
        account_id="dragon_anime_account",
    )
    contract = out.get("review_contract") or {}
    assert contract.get("has_hard_requirements") is False
    assert contract.get("required_deliverable") != "comparison_table"
    assert out.get("review_status") != "BLOCKED_NEEDS_EVIDENCE"


def test_endpoint_schema_import():
    from app.api.routes_content import critic_revise_endpoint
    from app.models.schemas import CriticReviseRequest

    assert critic_revise_endpoint is not None
    req = CriticReviseRequest(draft_title="t", draft_body="b")
    assert req.tone == "真实分享"
