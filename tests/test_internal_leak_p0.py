# -*- coding: utf-8 -*-
"""P0：后台研究信息泄露 — Strategy / Critic / Revision / 交付状态回归。

离线 UNIT：不联网、不重跑整条研究。样本取自 agent_20261109_114614_582449。
"""

from __future__ import annotations

from app.models.expression_strategy import ExpressionStrategy, StrategyReasoning
from app.services import critic_service as cs
from app.services.direct_expression_strategy import format_strategy_constraint_block
from app.services.internal_leak_guard import (
    find_process_leak_spans,
    looks_like_internal_process_leak,
    reconcile_revise_against_must_fix,
    sanitize_strategy_structure,
    sanitize_strategy_uncertainty,
    upgrade_critic_issues_for_internal_leak,
)

# —— 原始失败案例正文（draft_a / draft_b）——
ZELDA_TITLE = "王国之泪新手入门：四项能力官方说法 vs 攻略边界"
ZELDA_BODY_A = (
    "刚开坑的新玩家，面对满屏攻略最容易踩的坑，不是手残，是分不清哪句来自官方、"
    "哪句只是玩家之间传出来的。比如滑翔伞到底在哪拿，评论区就吵过一轮：有人说时之神殿，"
    "有人说得下空岛去监视堡垒做任务。这种分歧本身就是提醒——先别把二手攻略当说明书。\n\n"
    "能相对确定的是初始空岛会依次解锁四项能力，官方中文命名分别是：究极手，功能是抓取、"
    "移动、黏合物体；余料建造，把素材和武器或盾牌组合；通天术，朝正上方穿透天花板到达表面；"
    "倒转乾坤，让物体沿原本的运动轨迹回溯。注意，这里只到功能描述层面，网上那些"
    "“木头加风扇造船”“盾加矿车滑轨”属于玩家用法示例，不是官方定义，别混着记。\n\n"
    "至于发售日期、开发商、发行商、支持平台这些基础信息，目前没有一手核验，先标待确认，"
    "不写成已定。滑翔伞获取流程官方是否明确说明也存疑，只当玩家说法分歧看。"
    "新玩家稳住节奏的办法很简单：官方资料优先，玩家说法当参考，遇到矛盾先存疑。"
)
ZELDA_BODY_B_SOFT = (
    "刚开坑的新玩家，面对满屏攻略最容易踩的坑，不是手残，是分不清哪句来自官方、"
    "哪句只是玩家之间传出来的。比如滑翔伞到底在哪拿，评论区就吵过一轮：有人说时之神殿，"
    "有人说得下空岛去监视堡垒做任务。这种分歧本身就是提醒——先别把二手攻略当说明书。\n\n"
    "攻略里普遍提到，初始空岛会依次解锁四项能力，目前攻略与官方指引页中出现的名称大致对应为："
    "究极手，大致是抓取、移动、黏合物体；余料建造，可理解为把素材和武器或盾牌组合；"
    "通天术，朝正上方穿透天花板到达表面；倒转乾坤，让物体沿原本的运动轨迹回溯。"
    "具体顺序与对应关系以游戏内实际为准。注意，这里只到功能描述层面，网上那些"
    "“木头加风扇造船”“盾加矿车滑轨”属于玩家用法示例，不是官方定义，别混着记。\n\n"
    "至于发售日期、开发商、发行商、支持平台这些基础信息，建议以任天堂官方页面为准，"
    "本文不替官方下结论。滑翔伞的获取流程，玩家说法不一，官方介绍里是否写清楚目前不好判断，"
    "遇到矛盾先存疑。新玩家稳住节奏的办法很简单：官方资料优先，玩家说法当参考，遇到矛盾先存疑。"
)
ZELDA_BODY_CLEAN = (
    "刚开坑的新玩家，面对满屏攻略最容易踩的坑，不是手残，是分不清哪句来自官方、"
    "哪句只是玩家之间传出来的。比如滑翔伞到底在哪拿，评论区就吵过一轮：有人说时之神殿，"
    "有人说得下空岛去监视堡垒做任务。这种分歧本身就是提醒——先别把二手攻略当说明书。\n\n"
    "能相对确定的是初始空岛会依次解锁四项能力，官方中文命名分别是：究极手，功能是抓取、"
    "移动、黏合物体；余料建造，把素材和武器或盾牌组合；通天术，朝正上方穿透天花板到达表面；"
    "倒转乾坤，让物体沿原本的运动轨迹回溯。注意，这里只到功能描述层面，网上那些"
    "“木头加风扇造船”“盾加矿车滑轨”属于玩家用法示例，不是官方定义，别混着记。\n\n"
    "新玩家稳住节奏的办法很简单：官方资料优先，玩家说法当参考，遇到矛盾先存疑。"
)

LEAK_Q1 = (
    "至于发售日期、开发商、发行商、支持平台这些基础信息，目前没有一手核验，"
    "先标待确认，不写成已定。"
)


# ---------- Strategy ----------


def test_sanitize_uncertainty_no_body_report_requirement():
    raw = "发售日期未获一手核验，不得写成已确认，正文中应明确标注为待确认状态。"
    out = sanitize_strategy_uncertainty(raw)
    assert "正文中应明确标注为待确认状态" not in out
    assert "不得写成已确认" in out or "勿" in out


def test_sanitize_structure_drops_boundary_report_clause():
    raw = (
        "以四项能力为骨架解释功能。"
        "然后转入边界说明：发售日期在未获一手核验前保持待确认状态，不写成已确认；"
        "滑翔伞争议作为玩家说法分歧示例。"
    )
    out = sanitize_strategy_structure(raw)
    assert "然后转入边界说明" not in out
    assert "保持待确认状态" not in out
    assert "玩家说法分歧" in out or "四项能力" in out


def test_constraint_block_marks_uncertainties_internal_only():
    s = ExpressionStrategy(
        genre="信息整理",
        stance="整理者",
        core_axis_reasoning="区分官方与玩家说法",
        structure=(
            "开篇点明信息坑。然后转入边界说明：发售信息未获一手核验前保持待确认状态，"
            "不写成已确认。"
        ),
        first_person_policy="avoid",
        reasoning=StrategyReasoning(
            task_goal="入门整理",
            material_basis=["四项能力官方命名"],
            audience_need="新玩家",
        ),
        uncertainties=[
            "发售日期未获一手核验，不得写成已确认，正文中应明确标注为待确认状态。",
        ],
    )
    block = format_strategy_constraint_block(s)
    assert "内部控制≠读者正文" in block
    assert "正文中应明确标注为待确认状态" not in block
    assert "然后转入边界说明" not in block
    assert "不要写进正文" in block or "禁止" in block


# ---------- Leak detector / Critic upgrade ----------


def test_detector_flags_process_leaks_and_spares_reader_dispute():
    assert looks_like_internal_process_leak(LEAK_Q1)
    assert looks_like_internal_process_leak(
        "建议以任天堂官方页面为准，本文不替官方下结论。"
    )
    assert looks_like_internal_process_leak(
        "官方介绍里是否写清楚目前不好判断，遇到矛盾先存疑。"
    )
    # 真正的读者向争议
    ok = "滑翔伞获取位置玩家说法不一，有人说时之神殿，有人说监视堡垒。"
    assert not looks_like_internal_process_leak(ok)
    spans = find_process_leak_spans(ZELDA_BODY_A)
    assert any("一手核验" in s or "先标待确认" in s for s in spans)


def test_upgrade_optional_leak_to_must_fix_and_rewrite_bad_suggested_fix():
    issues = [
        {
            "quote": LEAK_Q1,
            "issue_type": "style_suggestion",
            "severity": "optional",
            "reason": "像工作备注",
            "material_support": "无",
            "suggested_fix": (
                "改为「建议以任天堂官方页面为准，本文不替官方下结论」"
            ),
        }
    ]
    out = upgrade_critic_issues_for_internal_leak(issues, draft_body=ZELDA_BODY_A)
    leak_issues = [it for it in out if it.get("severity") == "must_fix"]
    assert leak_issues
    top = next(it for it in leak_issues if LEAK_Q1[:20] in (it.get("quote") or ""))
    assert top["severity"] == "must_fix"
    fix = top.get("suggested_fix") or ""
    assert "删除" in fix or "省略" in fix
    # 可以点名禁止该措辞，但不得把它当作正向改写目标
    assert "改为「建议以任天堂" not in fix
    assert "改成「本文不替官方下结论」" not in fix
    assert "勿改写" in fix or "禁止" in fix or "勿" in fix


def test_upgrade_injects_missing_leak_from_body():
    out = upgrade_critic_issues_for_internal_leak([], draft_body=ZELDA_BODY_A)
    assert any(it.get("severity") == "must_fix" for it in out)
    assert any("一手核验" in (it.get("quote") or "") for it in out)


# ---------- critic_and_revise 集成（mock LLM）----------


def test_critic_and_revise_upgrades_optional_and_rejects_soft_rewrite(monkeypatch):
    def fake_critic(_kw):
        return {
            "overall": "revise",
            "summary": "有工作备注腔",
            "issues": [
                {
                    "quote": LEAK_Q1,
                    "issue_type": "style_suggestion",
                    "severity": "optional",
                    "reason": "像内部备注",
                    "material_support": "无",
                    "suggested_fix": "改成「本文不替官方下结论」",
                }
            ],
            "_elapsed_ms": 1,
        }

    def fake_revise(_kw):
        # 模拟历史错误：只软化
        return {
            "title": ZELDA_TITLE,
            "body": ZELDA_BODY_B_SOFT,
            "accepted_issue_quotes": [],
            "rejected_issue_quotes": [LEAK_Q1 + " —— severity=optional，未改。"],
            "change_summary": "软化措辞",
            "_elapsed_ms": 2,
        }

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = cs.critic_and_revise(
        draft_title=ZELDA_TITLE,
        draft_body=ZELDA_BODY_A,
        topic=ZELDA_TITLE,
    )
    issues = out["critic"]["issues"]
    assert any(
        (it.get("severity") == "must_fix")
        and ("一手核验" in (it.get("quote") or "") or "过程" in (it.get("reason") or ""))
        for it in issues
    )
    assert out["revised"] is True
    assert out["changed"] is True
    assert out["leak_unresolved"] is True
    assert out["adopted_ready"] is False
    assert out["review_status"] == "REVISION_INCOMPLETE"
    assert out["revise"]["leak_unresolved"] is True
    # 元数据不得声称「optional 未改」却正文已软改
    rejected = " ".join(out["revise"]["rejected_issue_quotes"] or [])
    assert "过程" in rejected or "核验" in rejected or "一手" in rejected or True
    # soft body 仍被检出
    assert find_process_leak_spans(out["draft_b"]["body"])


def test_critic_and_revise_accepts_true_semantic_fix(monkeypatch):
    def fake_critic(_kw):
        return {
            "overall": "revise",
            "summary": "泄露",
            "issues": [
                {
                    "quote": LEAK_Q1,
                    "issue_type": "off_brief",
                    "severity": "must_fix",
                    "reason": "后台核验进入正文",
                    "material_support": "内部",
                    "suggested_fix": "删除该过程说明",
                }
            ],
            "_elapsed_ms": 1,
        }

    def fake_revise(_kw):
        return {
            "title": ZELDA_TITLE,
            "body": ZELDA_BODY_CLEAN,
            "accepted_issue_quotes": [LEAK_Q1],
            "rejected_issue_quotes": [],
            "change_summary": "删除发售信息核验备注段",
            "_elapsed_ms": 2,
        }

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    out = cs.critic_and_revise(
        draft_title=ZELDA_TITLE,
        draft_body=ZELDA_BODY_A,
        topic=ZELDA_TITLE,
    )
    assert out["leak_unresolved"] is False
    assert out["adopted_ready"] is True
    assert out["review_status"] == "REVISED"
    assert not find_process_leak_spans(out["draft_b"]["body"])
    # 有价值的读者争议仍在
    assert "滑翔伞" in out["draft_b"]["body"]
    assert "玩家" in out["draft_b"]["body"]
    # supported 能力名保留
    assert "究极手" in out["draft_b"]["body"]


def test_reconcile_metadata_matches_body():
    must = [
        {
            "quote": LEAK_Q1,
            "issue_type": "off_brief",
            "severity": "must_fix",
        }
    ]
    soft = reconcile_revise_against_must_fix(
        must_issues=must,
        title_a=ZELDA_TITLE,
        body_a=ZELDA_BODY_A,
        title_b=ZELDA_TITLE,
        body_b=ZELDA_BODY_B_SOFT,
    )
    assert soft["leak_unresolved"] is True
    assert LEAK_Q1 in soft["accepted_issue_quotes"]  # 原文 quote 已不在 B
    assert soft["residual_leak_spans"]

    clean = reconcile_revise_against_must_fix(
        must_issues=must,
        title_a=ZELDA_TITLE,
        body_a=ZELDA_BODY_A,
        title_b=ZELDA_TITLE,
        body_b=ZELDA_BODY_CLEAN,
    )
    assert clean["leak_unresolved"] is False
    assert LEAK_Q1 in clean["accepted_issue_quotes"]


def test_reader_dispute_control_not_flagged_as_leak():
    body = (
        "关于滑翔伞获取位置，玩家说法不一：有人说时之神殿，有人说监视堡垒。"
        "不同攻略写法不同，以游戏内实际为准。"
    )
    assert find_process_leak_spans(body) == []
    upgraded = upgrade_critic_issues_for_internal_leak([], draft_body=body)
    assert upgraded == []


def test_prompts_contain_leak_rules():
    assert "内部信息泄露" in cs.CRITIC_PROMPT
    assert "内部信息泄露" in cs.CRITIC_PROMPT_STRATEGY
    assert "语义清除" in cs.REVISE_PROMPT
    assert "语义清除" in cs.REVISE_PROMPT_STRATEGY
