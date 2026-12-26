# -*- coding: utf-8 -*-
"""阶段 B：共享路径 Prompt 回归。

原「逐字等于改前快照」约束已被 2026-11-09 P0（内部信息泄露）有意打破：
共享路径 CRITIC/REVISE 必须包含泄露 must_fix 与语义清除纪律。
本文件改为：
1) 共享路径仍不得混入策略三段审查；
2) 必须包含内部信息泄露护栏关键句。
"""

from __future__ import annotations

from langchain_core.prompts import ChatPromptTemplate

from app.services import critic_service as cs


def _render(template: str, kw: dict) -> str:
    return ChatPromptTemplate.from_template(template).format_prompt(**kw).to_messages()[
        0
    ].content


KW_CRITIC = {
    "task_context": "【写稿要求】\n- 真实分享",
    "topic": "小小梦魇2 手残能玩吗",
    "reason": "评论在争论",
    "audience": "大学生女性",
    "tone": "真实分享",
    "audience_insights": "【材料】\n- 某评论说很难",
    "review_contract_text": "（无硬性契约）",
    "protected_content_block": "（无受保护内容）",
    "draft_title": "小小梦魇2 手残能玩吗",
    "draft_body": "正文内容。\n第二段。",
}

KW_REVISE = dict(KW_CRITIC)
KW_REVISE["critic_json"] = '{"overall":"pass","summary":"ok","issues":[]}'


def test_shared_critic_prompt_keeps_non_strategy_shape():
    shared = _render(cs.CRITIC_PROMPT, KW_CRITIC)
    assert "审查分三段" not in shared
    assert "strategy_error" not in shared
    assert "内部信息泄露" in shared
    assert "must_fix" in shared
    assert "本文不替官方下结论" in shared


def test_shared_revise_prompt_has_semantic_leak_fix():
    shared = _render(cs.REVISE_PROMPT, KW_REVISE)
    assert "策略层问题" not in shared
    assert "语义清除" in shared
    assert "本文不替官方下结论" in shared


def test_strategy_prompt_is_separate_and_not_used_in_shared_path():
    """策略版 Prompt 必须是独立常量，不能污染共享路径。"""
    assert cs.CRITIC_PROMPT_STRATEGY is not cs.CRITIC_PROMPT
    assert cs.REVISE_PROMPT_STRATEGY is not cs.REVISE_PROMPT
    shared = _render(cs.CRITIC_PROMPT, KW_CRITIC)
    assert "审查分三段" not in shared
    assert "strategy_error" not in shared
