# -*- coding: utf-8 -*-
"""M11-0：`creation_goal` / `research_request` 到达选题 LLM —— 接线回归测试。

背景（鹿乃案例，2026-11-14）
--------------------------------
`creation_goal`（最终创作承诺）已存在于 Schema / Brief / Writer / Strategy 四处，
**唯独选题层漏了**：`build_content_opportunities` 的 `intent_block` 只写

    创作目标：{task_goal}

而 `task_goal` 是**旧兼容总线**，鹿乃案例实测内容为：

    写一篇面向小红书的鹿乃新人向推荐笔记：…；区分平台上的粉丝安利与可核验的公开信息；…

即「研究阶段要区分信息来源」被标成了「创作目标」。
`intent_block` 的 Prompt 规则 1 又要求「机会必须能指向证据中的笔记标题或评论原文」，
但**没有告诉 LLM「要服务于哪一项交付要求」** → 选题变成盲选。

M11-0 修的是这条**接线**，不是新功能：
  - M11-0a：`direct_insights_service._compose_intent_fields` 提取两个新字段
  - M11-0b：`content_opportunity.build_content_opportunities` 新增入参 + `intent_block` 两行
  - M11-0c：`content_opportunity_prompt.txt` 明确两行各自的职责

本文件守住四件事：
  1. `creation_goal` 真的进了传给选题 LLM 的 `intent_block`（值必须逐字相等）；
  2. `research_request` 也进了 `intent_block`；
  3. **B2.1 不变式**：`creation_goal` 为空时，`task_goal` **不得**被标成创作目标；
  4. **零新增 LLM 调用**：选题 LLM 仍只调 1 次。

同时守住「不越界」：`task_goal` 的研究要求原文**不丢**（只是不再冒充创作目标）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest


# 鹿乃案例真实字段（取自 data/raw/direct_tasks/dt_950a2cbba4ff4adfaa4644de.json）
KANO_CREATION_GOAL = (
    "面向还不认识鹿乃的小红书读者，写一篇新人向推荐笔记，"
    "介绍她是谁、为什么值得听，并给出入门听歌路径。"
)
KANO_RESEARCH_REQUEST = (
    "核实鹿乃的代表作与曲目归属等可核验公开信息，"
    "区分粉丝安利说法与官方/公开可查信息。"
)
KANO_TASK_GOAL = (
    "写一篇面向小红书的鹿乃新人向推荐笔记：向不认识她的读者介绍她、说明为什么值得听、"
    "怎么入门；区分平台上粉丝安利与可核验的公开信息；代表作推荐尽量有依据"
)
KANO_ANGLE = "新人向推荐与入门听歌路径"
KANO_SUBJECT = "鹿乃（VTuber / 唱见）"


def _note(nid: str = "aaaaaaaaaaaaaaaaaaaaaaaa", *, title: str = "帖A") -> Any:
    from app.models.schemas import NoteItem

    return NoteItem(
        title=title,
        content="正文内容" * 20,
        likes=10,
        url=f"https://www.xiaohongshu.com/explore/{nid}",
    )


class _CapturingChain:
    """捕获选题 LLM 的入参，并返回可解析的假 JSON。"""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def invoke(self, vars: Dict[str, Any]) -> str:
        self.calls.append(vars)
        return json.dumps(
            {
                "opportunities": [
                    {
                        "title": "新人向入门听歌路径",
                        "audience_need": "不了解鹿乃的人怎么入门",
                        "claim_type": "interpretation",
                        "novelty": "n",
                        "limitations": "lim",
                        "evidence": [
                            {
                                "note_id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                                "note_title": "帖A",
                                "kind": "body",
                                "text": "正文内容",
                            }
                        ],
                    }
                ],
                "limitations": [],
            },
            ensure_ascii=False,
        )

    def __or__(self, other: Any) -> "_CapturingChain":
        return self


class _PipeStart:
    def __init__(self, chain: _CapturingChain) -> None:
        self._chain = chain

    def __or__(self, other: Any) -> _CapturingChain:
        return self._chain


@pytest.fixture()
def capture_opp_llm():
    """把选题 LLM 换成可捕获的假实现，返回 (chain, build 调用)。"""
    chain = _CapturingChain()

    with patch(
        "app.services.content_opportunity.ChatPromptTemplate.from_template",
        return_value=_PipeStart(chain),
    ), patch(
        "app.services.content_opportunity._build_llm", return_value=object()
    ), patch(
        "app.services.content_opportunity.StrOutputParser", return_value=object()
    ):
        yield chain


# ── 1. creation_goal 真的进了 intent_block ───────────────────────────


def test_creation_goal_reaches_opportunity_llm(capture_opp_llm):
    """M11-0 核心断言：意图块含「创作目标（交付承诺）」且值 == brief.creation_goal。"""
    from app.services.content_opportunity import build_content_opportunities

    pack = build_content_opportunities(
        [_note()],
        research_subject=KANO_SUBJECT,
        task_goal=KANO_TASK_GOAL,
        content_angle=KANO_ANGLE,
        creation_goal=KANO_CREATION_GOAL,
        research_request=KANO_RESEARCH_REQUEST,
        use_llm=True,
    )

    assert capture_opp_llm.calls, "选题 LLM 应被调用一次"
    block = capture_opp_llm.calls[0]["intent_block"]
    # 值必须逐字相等（不是截断、不是改写）
    assert f"创作目标（交付承诺）：{KANO_CREATION_GOAL}" in block
    assert KANO_CREATION_GOAL in block
    # 研究请求也必须在
    assert f"研究请求（需核实）：{KANO_RESEARCH_REQUEST}" in block
    # 主题与角度仍在
    assert KANO_SUBJECT in block
    assert KANO_ANGLE in block
    assert pack.opportunities


def test_task_goal_not_labelled_as_creation_goal(capture_opp_llm):
    """task_goal 是旧总线：可见但**不得**被标成创作目标（B2.1）。"""
    from app.services.content_opportunity import build_content_opportunities

    build_content_opportunities(
        [_note()],
        research_subject=KANO_SUBJECT,
        task_goal=KANO_TASK_GOAL,
        content_angle=KANO_ANGLE,
        creation_goal=KANO_CREATION_GOAL,
        research_request=KANO_RESEARCH_REQUEST,
        use_llm=True,
    )

    block = capture_opp_llm.calls[0]["intent_block"]
    assert "创作目标（交付承诺）：" + KANO_TASK_GOAL not in block
    # 研究要求原文不丢，只是降级为背景
    assert KANO_TASK_GOAL in block
    assert "任务背景（旧 task_goal，非创作承诺）" in block


# ── 2. B2.1 不变式：creation_goal 为空时不得顶替 ──────────────────────


def test_empty_creation_goal_does_not_promote_task_goal(capture_opp_llm):
    """无创作承诺时，task_goal 只能作背景，**不得**被标成创作目标。"""
    from app.services.content_opportunity import build_content_opportunities

    build_content_opportunities(
        [_note()],
        research_subject=KANO_SUBJECT,
        task_goal=KANO_TASK_GOAL,
        content_angle=KANO_ANGLE,
        creation_goal="",
        research_request=KANO_RESEARCH_REQUEST,
        use_llm=True,
    )

    block = capture_opp_llm.calls[0]["intent_block"]
    assert "创作目标（交付承诺）" not in block
    assert "任务背景（非自动创作承诺）：" + KANO_TASK_GOAL in block
    # 研究请求仍在（它是独立维度，不依赖 creation_goal）
    assert KANO_RESEARCH_REQUEST in block


def test_no_intent_fields_yields_placeholder(capture_opp_llm):
    """全空时仍渲染占位符，不产出空意图块。"""
    from app.services.content_opportunity import build_content_opportunities

    build_content_opportunities([_note()], use_llm=True)

    block = capture_opp_llm.calls[0]["intent_block"]
    assert block == "（无单独意图字段）"


# ── 3. 零新增 LLM 调用 ───────────────────────────────────────────────


def test_opportunity_llm_call_count_unchanged(capture_opp_llm):
    """M11-0 只是接线：选题 LLM 仍只调 1 次。"""
    from app.services.content_opportunity import build_content_opportunities

    build_content_opportunities(
        [_note()],
        research_subject=KANO_SUBJECT,
        task_goal=KANO_TASK_GOAL,
        content_angle=KANO_ANGLE,
        creation_goal=KANO_CREATION_GOAL,
        research_request=KANO_RESEARCH_REQUEST,
        use_llm=True,
    )

    assert len(capture_opp_llm.calls) == 1


# ── 4. Direct 链路接线（M11-0a） ──────────────────────────────────────


def test_compose_intent_fields_extracts_creation_goal_from_brief():
    """M11-0a：从 brief 提取 creation_goal / research_request（rec 无该字段时）。"""
    from app.services.direct.insights_service import _compose_intent_fields

    rec = {
        "subject": KANO_SUBJECT,
        "user_goal": KANO_TASK_GOAL,
        "content_angle": KANO_ANGLE,
        "research_brief": {
            "subject": KANO_SUBJECT,
            "task_goal": KANO_TASK_GOAL,
            "content_angle": KANO_ANGLE,
            "creation_goal": KANO_CREATION_GOAL,
            "research_request": KANO_RESEARCH_REQUEST,
        },
    }

    fields = _compose_intent_fields(rec)
    assert fields["creation_goal"] == KANO_CREATION_GOAL
    assert fields["research_request"] == KANO_RESEARCH_REQUEST
    # 既有字段不得被破坏
    assert fields["research_subject"] == KANO_SUBJECT
    assert fields["task_goal"] == KANO_TASK_GOAL
    assert fields["content_angle"] == KANO_ANGLE


def test_compose_intent_fields_prefers_rec_over_brief():
    """rec 顶层字段优先于 brief（与 direct_writer_service 的既有写法一致）。"""
    from app.services.direct.insights_service import _compose_intent_fields

    rec = {
        "subject": KANO_SUBJECT,
        "user_goal": KANO_TASK_GOAL,
        "content_angle": KANO_ANGLE,
        "creation_goal": "rec 层创作目标",
        "research_request": "rec 层研究请求",
        "research_brief": {
            "creation_goal": KANO_CREATION_GOAL,
            "research_request": KANO_RESEARCH_REQUEST,
        },
    }

    fields = _compose_intent_fields(rec)
    assert fields["creation_goal"] == "rec 层创作目标"
    assert fields["research_request"] == "rec 层研究请求"


def test_compose_intent_fields_empty_when_absent():
    """两者都缺时必须为空串，**不得**用 task_goal 顶替（B2.1）。"""
    from app.services.direct.insights_service import _compose_intent_fields

    rec = {"subject": "S", "user_goal": KANO_TASK_GOAL, "research_brief": {}}
    fields = _compose_intent_fields(rec)
    assert fields["creation_goal"] == ""
    assert fields["research_request"] == ""
    assert fields["task_goal"] == KANO_TASK_GOAL


def test_direct_build_passes_creation_goal_to_builder(monkeypatch):
    """M11-0a→b：Direct 链路把两个新字段真正传给 build_content_opportunities。

    这条守的是**接线本身**（不是 `_compose_intent_fields` 的返回值）——
    若 `_build_from_task_materials` 忘了传这两个 kwarg，测试必须失败。
    """
    from app.services.direct import insights_service as dis

    captured: Dict[str, Any] = {}

    def _build(notes, **kw):
        captured.update(kw)
        return dis.OpportunityPack(opportunities=[], observed_facts=[], limitations=[])

    rec = {
        "task_id": "dt_test_m11_0",
        "subject": KANO_SUBJECT,
        "user_goal": KANO_TASK_GOAL,
        "content_angle": KANO_ANGLE,
        "run_id": "run_x",
        "research_brief": {
            "creation_goal": KANO_CREATION_GOAL,
            "research_request": KANO_RESEARCH_REQUEST,
        },
    }

    monkeypatch.setattr(
        dis,
        "load_task_bound_items",
        lambda _rec: ("run_x", [{"title": "帖A", "content": "正文"}], {}),
    )
    monkeypatch.setattr(dis, "items_to_note_items", lambda items, **kw: [_note()])
    monkeypatch.setattr(dis, "count_materials_with_comment_text", lambda _n: 0)

    dis._build_from_task_materials(rec, build_fn=_build)

    assert captured["creation_goal"] == KANO_CREATION_GOAL
    assert captured["research_request"] == KANO_RESEARCH_REQUEST
    # 既有字段不得被破坏
    assert captured["task_goal"] == KANO_TASK_GOAL
    assert captured["research_subject"] == KANO_SUBJECT
    assert captured["content_angle"] == KANO_ANGLE


def test_direct_build_without_creation_goal_passes_empty(monkeypatch):
    """无创作目标时传空串（不得用 task_goal 顶替）——B2.1 在接线层同样成立。"""
    from app.services.direct import insights_service as dis

    captured: Dict[str, Any] = {}

    def _build(notes, **kw):
        captured.update(kw)
        return dis.OpportunityPack(opportunities=[], observed_facts=[], limitations=[])

    rec = {
        "task_id": "dt_test_m11_0_empty",
        "subject": KANO_SUBJECT,
        "user_goal": KANO_TASK_GOAL,
        "content_angle": KANO_ANGLE,
        "run_id": "run_y",
        "research_brief": {},
    }

    monkeypatch.setattr(
        dis,
        "load_task_bound_items",
        lambda _rec: ("run_y", [{"title": "帖A", "content": "正文"}], {}),
    )
    monkeypatch.setattr(dis, "items_to_note_items", lambda items, **kw: [_note()])
    monkeypatch.setattr(dis, "count_materials_with_comment_text", lambda _n: 0)

    dis._build_from_task_materials(rec, build_fn=_build)

    assert captured["creation_goal"] == ""
    assert captured["research_request"] == ""
    assert captured["task_goal"] == KANO_TASK_GOAL


# ── 5. Prompt 职责说明（M11-0c） ──────────────────────────────────────


def test_prompt_documents_intent_line_roles():
    """M11-0c：Prompt 必须讲清各行职责，否则接线等于没接。"""
    from app.services.content_opportunity import _load_opp_prompt

    prompt = _load_opp_prompt()
    assert "创作目标（交付承诺）" in prompt
    assert "研究请求（需核实）" in prompt
    # 创作目标是「判断材料价值的依据」
    assert "判断材料" in prompt and "依据" in prompt
    # 研究请求不自动成为卖点
    assert "不自动成为文章卖点" in prompt
    # 旧总线不得当创作目标
    assert "不得" in prompt
    # Prompt 变量占位符必须仍然存在（否则模板渲染会失败）
    assert "{intent_block}" in prompt


def test_prompt_still_renders_all_placeholders():
    """加了说明段后，模板所有占位符仍可渲染（防止漏变量）。"""
    from app.services.content_opportunity import _load_opp_prompt

    prompt = _load_opp_prompt()
    for var in (
        "{max_n}",
        "{account_block}",
        "{intent_block}",
        "{fictional_auth_block}",
        "{user_feedback_block}",
        "{history_feedback_block}",
        "{conversation_context_block}",
        "{evidence_json}",
    ):
        assert var in prompt, f"Prompt 缺少占位符 {var}"
