# -*- coding: utf-8 -*-
"""UNIT：review_contract 抽取 + 完成度门禁（不调 LLM）。"""
from __future__ import annotations

from app.services import critic_service as cs
from app.services.review_contract import (
    STATUS_BLOCKED,
    STATUS_PASS,
    STATUS_REVISED,
    build_review_contract,
    evaluate_completeness,
)

COFFEE_GOAL = (
    "请做三款意式机对照表：《百胜图》《心想》《德龙》，"
    "对比出杯稳定、噪音、清洁成本。"
)
COFFEE_INSIGHTS = """
《百胜图》半自动，出杯稳定但学习成本高，蒸汽打奶有力，日常清洁要刷锅炉。
《心想》小型胶囊机，出杯快噪音低，胶囊耗材贵，几乎不用洗管路。
《德龙》家用半自动，噪音中等，蒸汽一般，除垢周期明确。
"""
COFFEE_TABLE = """
| 机型 | 出杯 | 噪音 | 清洁 |
| --- | --- | --- | --- |
| 百胜图 | 稳、要练手 | 中 | 要刷锅炉 |
| 心想 | 快、胶囊 | 低 | 几乎免洗 |
| 德龙 | 家用稳 | 中 | 除垢周期明确 |
"""
COFFEE_PROSE = "心想很小巧，上班族能接受。百胜图更像练手神器。"

NIGHTMARE_GOAL = (
    "最终创作要求：写《小小梦魇 2》《食人花》《纸人》三款游戏对照表，"
    "对比操作负担、惊吓方式和适合谁。"
)
NIGHTMARE_THIN = """
《小小梦魇 2》合作解谜，手残也能过；评论里有人说冷门但体验完整。
另外两款只在标题里被点过名。
"""
NIGHTMARE_DRAFT = (
    "小小梦魇 2 真的冷门吗？我玩下来手残也能过，合作解谜很有成就感。"
    "想找类似体验的可以看看名单，但这里先讲这一款。"
)


def test_extracts_comparison_contract_from_goal():
    c = build_review_contract(task_goal=COFFEE_GOAL)
    assert c["has_hard_requirements"] is True
    assert c["required_deliverable"] == "comparison_table"
    assert "百胜图" in c["required_objects"]
    assert "德龙" in c["required_objects"]


def test_no_contract_without_comparison_markers():
    c = build_review_contract(task_goal="写一篇试用期吐槽，口吻真实")
    assert c["has_hard_requirements"] is False


def test_task_context_account_ban_does_not_create_comparison_contract():
    """task_context（常含账号禁令）不再参与硬性交付抽取。"""
    polluted = (
        "【账号风格与方向参考】\n"
        "写作时注意（账号侧禁令提示，不是用户点名的交付物）："
        "不编造未在素材中出现的具体剧情或设定对照表"
    )
    c = build_review_contract(
        task_goal="郴州旅游分享类",
        task_context=polluted,
    )
    assert c["has_hard_requirements"] is False
    assert c.get("required_deliverable") != "comparison_table"


def test_core_met_when_table_covers_objects():
    c = build_review_contract(task_goal=COFFEE_GOAL)
    ev = evaluate_completeness(
        draft_title="三款意式机对照",
        draft_body=COFFEE_TABLE,
        contract=c,
        audience_insights=COFFEE_INSIGHTS,
    )
    assert ev["core_met"] is True
    assert ev["evidence_sufficient"] is True


def test_missing_table_with_enough_evidence():
    c = build_review_contract(task_goal=COFFEE_GOAL)
    ev = evaluate_completeness(
        draft_title="随便聊聊",
        draft_body=COFFEE_PROSE,
        contract=c,
        audience_insights=COFFEE_INSIGHTS,
    )
    assert ev["core_met"] is False
    assert ev["evidence_sufficient"] is True


def test_negation_mention_is_not_evidence():
    c = build_review_contract(task_goal=NIGHTMARE_GOAL)
    ev = evaluate_completeness(
        draft_title="冷门吗",
        draft_body=NIGHTMARE_DRAFT,
        contract=c,
        audience_insights="没有《食人花》《纸人》的具体操作，只有小小梦魇 2 可写。",
    )
    assert ev["evidence_sufficient"] is False


def test_missing_table_thin_evidence_blocked_shape():
    c = build_review_contract(task_goal=NIGHTMARE_GOAL)
    ev = evaluate_completeness(
        draft_title="冷门吗",
        draft_body=NIGHTMARE_DRAFT,
        contract=c,
        audience_insights=NIGHTMARE_THIN,
    )
    assert ev["core_met"] is False
    assert ev["evidence_sufficient"] is False
    assert any("食人花" in x or "纸人" in x or "不足两款" in x for x in ev["missing_evidence"])


def _fake_pass(_kw):
    return {"overall": "pass", "summary": "无明显问题", "issues": [], "_elapsed_ms": 1}


def test_pass_when_core_done_no_must_fix(monkeypatch):
    monkeypatch.setattr(cs, "run_critic_pass", _fake_pass)
    out = cs.critic_and_revise(
        draft_title="三款意式机对照",
        draft_body=COFFEE_TABLE,
        task_goal=COFFEE_GOAL,
        audience_insights=COFFEE_INSIGHTS,
    )
    assert out["review_status"] == STATUS_PASS
    assert out["changed"] is False
    assert out["draft_b"]["body"] == COFFEE_TABLE.strip()
    assert out["adopted_ready"] is False


def test_wording_only_when_core_already_met(monkeypatch):
    def fake_critic(_kw):
        return {
            "overall": "revise",
            "summary": "冷门缺依据",
            "issues": [
                {
                    "quote": "冷门",
                    "issue_type": "insufficient_evidence",
                    "severity": "must_fix",
                    "reason": "材料没有销量数据",
                    "material_support": "无",
                    "suggested_fix": "改成个人感受",
                }
            ],
            "_elapsed_ms": 1,
        }

    def fake_revise(kw):
        body = kw["draft_body"].replace("冷门吗", "对我来说偏小众")
        return {
            "title": kw["draft_title"],
            "body": body,
            "accepted_issue_quotes": ["冷门"],
            "rejected_issue_quotes": [],
            "change_summary": "只改冷门措辞",
            "_elapsed_ms": 1,
        }

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    original = COFFEE_TABLE.replace("出杯", "出杯，有人觉得冷门吗")
    out = cs.critic_and_revise(
        draft_title="对照",
        draft_body=original,
        task_goal=COFFEE_GOAL,
        audience_insights=COFFEE_INSIGHTS,
    )
    assert out["review_status"] == STATUS_REVISED
    assert "百胜图" in out["draft_b"]["body"]
    assert "德龙" in out["draft_b"]["body"]
    assert abs(len(out["draft_b"]["body"]) - len(original)) < 30
    assert out["adopted_ready"] is True


def test_revise_fills_table_when_evidence_enough(monkeypatch):
    monkeypatch.setattr(cs, "run_critic_pass", _fake_pass)

    def fake_revise(_kw):
        return {
            "title": "三款对照",
            "body": COFFEE_TABLE,
            "accepted_issue_quotes": [],
            "rejected_issue_quotes": [],
            "change_summary": "补了对照表",
            "_elapsed_ms": 1,
        }

    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = cs.critic_and_revise(
        draft_title="聊聊胶囊机",
        draft_body=COFFEE_PROSE,
        task_goal=COFFEE_GOAL,
        audience_insights=COFFEE_INSIGHTS,
    )
    assert out["review_status"] == STATUS_REVISED
    assert out["completeness"]["core_met"] is True
    assert out["adopted_ready"] is True
    assert "心想" in out["draft_b"]["body"]


def test_blocked_when_comparison_evidence_missing(monkeypatch):
    called = {"revise": False}

    def fake_revise(_kw):
        called["revise"] = True
        return {"title": "编造对照", "body": "三款都很好很好很好", "change_summary": "不该到这"}

    monkeypatch.setattr(cs, "run_critic_pass", _fake_pass)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = cs.critic_and_revise(
        draft_title="冷门吗",
        draft_body=NIGHTMARE_DRAFT,
        task_goal=NIGHTMARE_GOAL,
        audience_insights=NIGHTMARE_THIN,
    )
    assert called["revise"] is False
    assert out["review_status"] == STATUS_BLOCKED
    assert out["adopted_ready"] is False
    assert out["changed"] is False
    assert out["draft_b"]["body"] == NIGHTMARE_DRAFT
    assert out["completeness"]["core_met"] is False


def test_incomplete_revise_not_adopted(monkeypatch):
    monkeypatch.setattr(cs, "run_critic_pass", _fake_pass)

    def fake_revise(_kw):
        return {
            "title": "还是散文",
            "body": COFFEE_PROSE + " 顺手改了个开头。",
            "accepted_issue_quotes": [],
            "rejected_issue_quotes": [],
            "change_summary": "没补表",
            "_elapsed_ms": 1,
        }

    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = cs.critic_and_revise(
        draft_title="聊聊",
        draft_body=COFFEE_PROSE,
        task_goal=COFFEE_GOAL,
        audience_insights=COFFEE_INSIGHTS,
    )
    assert out["completeness"]["core_met"] is False
    assert out["adopted_ready"] is False
    assert out["review_status"] in (STATUS_REVISED, STATUS_BLOCKED)


def test_legacy_request_without_contract_unchanged(monkeypatch):
    monkeypatch.setattr(cs, "run_critic_pass", _fake_pass)
    out = cs.critic_and_revise(draft_title="原标题", draft_body="原正文一段。")
    assert out["review_status"] == STATUS_PASS
    assert out["changed"] is False
    assert out["review_contract"]["has_hard_requirements"] is False
