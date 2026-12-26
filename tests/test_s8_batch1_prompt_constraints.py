# -*- coding: utf-8 -*-
"""S8 批次 1：Prompt 层的约束（A4 + A5 的 Prompt 侧）。

只断言 **Prompt 文本本身**的约束，不调 LLM。
"""
from __future__ import annotations

from pathlib import Path

PROMPTS = Path("app/prompts")


def _read(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def test_material_chat_prompt_has_research_state_slot():
    text = _read("material_chat_prompt.txt")
    assert "{research_state}" in text


def test_material_chat_commit_prompt_has_research_state_slot():
    text = _read("material_chat_commit_prompt.txt")
    assert "{research_state}" in text


def test_digest_prompt_has_research_state_slot():
    text = _read("material_chat_digest_prompt.txt")
    assert "{research_state}" in text


def test_prompt_distinguishes_findings_from_inference():
    """要求区分已确认研究发现与未验证推断。"""
    text = _read("material_chat_prompt.txt")
    assert "尚未验证的推断" in text
    assert "已确认的研究发现" in text


def test_prompt_forbids_inventing_ui_objects():
    """不得要求用户操作页面上不存在的对象。"""
    text = _read("material_chat_prompt.txt")
    assert "两栏" in text and "素材卡" in text  # 以禁止形式出现
    assert "当前页面不存在或当前不可用" in text
    assert "让用户去写检索词" in text
    assert "那是你的活" in text


def test_prompt_forbids_claiming_findings_without_result():
    text = _read("material_chat_prompt.txt")
    assert "尚未产生研究发现" in text
    assert "不得宣称已有观点分布" in text
    assert "不得拿笔记条数冒充研究结果" in text


def test_prompt_requires_counter_evidence_discipline():
    text = _read("material_chat_prompt.txt")
    assert "不存在反对意见" in text
    assert "不得" in text


def test_prompt_keeps_agent_judgement_space():
    """保留 Agent 自行判断、必要时自然询问的原则。"""
    text = _read("material_chat_prompt.txt")
    assert "根据上下文的判断空间" in text
    assert "意图明确就直接推进" in text


def test_discovery_brief_prompt_forbids_fake_ui_and_user_work():
    """A4：Discovery Brief 不得提出不存在的操作，也不得把活推给用户。"""
    text = _read("discovery_brief_prompt.txt")
    assert "两栏" in text and "素材卡" in text and "草表" in text
    assert "不得要求用户操作页面上不存在或当前不可用的东西" in text
    assert "让用户自己去整理材料、设计检索词" in text


def test_intent_prompt_keeps_pure_research_task_as_research():
    """纯研究任务的 task_goal 不得改写成写稿准备。"""
    text = _read("intent_analysis_prompt.txt")
    assert "纯研究任务的 task_goal 必须保持研究目的本身" in text
    assert "为写稿准备" in text  # 以反例形式出现


def test_intent_prompt_treats_keywords_as_signals_not_rules():
    """S8-B1 收尾：判断依据是「是否具有明确创作目标」，关键词只是**线索**。

    ⚠️ 不得退化成「出现『写一篇』就判创作、出现『研究』就判研究」的机械分类。
    """
    text = _read("intent_analysis_prompt.txt")
    assert "不是穷举规则" in text
    assert "不得仅凭某个词出现与否机械分类" in text
    # 必须给出「不含关键词」的两种情形
    assert "我想了解一下大家对狐狸这个角色的看法" in text
    assert "我准备做一期关于狐狸的内容，先看看大家怎么看" in text
    # 必须保留「先研究、之后再决定」的定位
    assert "先研究、之后再决定是否创作" in text
    # 必须保留自然询问的能力
    assert "用一句自然的话问用户" in text


def test_no_prompt_has_newly_required_placeholder_missing():
    """所有 Prompt 里 {research_state} 都有对应实参传入。"""
    for name in (
        "material_chat_prompt.txt",
        "material_chat_commit_prompt.txt",
        "material_chat_digest_prompt.txt",
    ):
        assert "{research_state}" in _read(name)


def test_prompt_forbids_inheriting_own_fictional_ui():
    """S8-B1 根因：Agent 沿用自己历史上编的虚构 UI（「素材卡」）。

    实测《萨宁》会话：历史 discovery_brief 消息里写了「萨宁争议段素材卡」，
    下一轮 material_chat 就跟着说「素材卡现在只填了半张」⇒
    必须显式禁止沿用自己以前编的说法。
    """
    for name in (
        "material_chat_prompt.txt",
        "material_chat_commit_prompt.txt",
        "material_chat_digest_prompt.txt",
        "discovery_brief_prompt.txt",
    ):
        text = _read(name)
        assert "素材卡" in text, name
        assert "不得沿用" in text or "必须" in text, name


def test_discovery_brief_allows_content_structure_not_ui_name():
    """「指控/辩护分成两边」是内容结构，可用；但不得说成页面上的表格/卡片。"""
    text = _read("discovery_brief_prompt.txt")
    assert "内容结构" in text
    assert "不要说成页面上的某个表格/卡片/栏位" in text

