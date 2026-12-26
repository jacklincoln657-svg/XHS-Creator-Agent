# -*- coding: utf-8 -*-
"""Strategy「创作目标」输入隔离 —— 回归测试。

背景（鹿乃案例，2026-11-13）
--------------------------------
`decide_expression_strategy()` 原先只有一个 `task_goal` 形参，
Prompt 又把它渲染成「创作目标：{task_goal}」。

`task_goal` 是**旧兼容总线**，可同时含创作与研究表述。鹿乃案例实测它的内容是：

    写一篇面向小红书的 VTuber 推荐向笔记：…；**区分平台上的粉丝安利与可核验的公开信息**；
    代表作推荐要尽量有依据…

于是「研究阶段要区分信息来源」被标成了「创作目标」，
Strategy 据此在 structure 里规划出一段「单列一节区分…让读者知道哪些能信」，
Writer 把它当硬约束执行，成稿多出一段读者向的「需要分清的是…不是标准答案」。

修复：Strategy 增加独立的 `creation_goal`（最终创作承诺）输入，
`task_goal` 保留但明确降级为「任务背景（非创作承诺）」。

本文件守住三件事：
  1. 创作目标不含研究要求；
  2. 创作目标不重复标题（含 resolve_final_creation_goal 的「标题｜角度」拼接串）；
  3. **不过度禁止** —— 选题本身就是辨析时，合法创作目标不得被拦下。
"""
from __future__ import annotations

from typing import Any, Dict

import pytest


# ── 鹿乃案例真实字段（只截取与断言有关的片段） ─────────────────────

KANO_TITLE = "从「春に落ちて」9999次循环说起：给第一次听鹿乃的人一条不踩雷的入门听歌路径"

KANO_TASK_GOAL = (
    "写一篇面向小红书的 VTuber 推荐向笔记：向还不认识鹿乃的读者介绍她，"
    "说明为什么值得听、怎么入门；"
    "区分平台上的粉丝安利与可核验的公开信息；"
    "代表作推荐要尽量有依据，不确定的曲目归属不要写成定论。"
)

KANO_CREATION_GOAL = (
    "面向还不认识鹿乃的小红书读者，写一篇新人向推荐笔记，"
    "介绍她是谁、为什么值得听，并给出入门听歌路径。"
)

KANO_ANGLE = (
    "还不认识鹿乃的读者想知道「从哪首开始听、为什么值得听」，而不是被丢一堆曲名；"
    "已有笔记里有人把单曲循环到 9999 次并写心路历程，"
    "说明「一首歌反复听」是真实的入坑入口，但缺少面向新人的路径整理。"
)

KANO_REASON = (
    "现有样本里没有新人向入门路径帖：可视化设计帖偏信息图、CD 收集帖偏收藏向、"
    "live repo 偏现场体验。此角度把「单曲循环」这个真实听歌行为转成可执行的入门顺序，"
    "并明确区分「可核验的公开信息」与「粉丝个人感受」。"
)

# 研究要求用词（出现在 task_goal / research_request 里，不该出现在创作目标里）
RESEARCH_MARKERS = ("区分", "核实", "查证", "待确认", "不写成定论")


def _snapshot(**overrides: Any) -> Dict[str, Any]:
    """构造 Strategy 输入快照（缺省用鹿乃案例真实字段）。"""
    from app.services.direct_expression_strategy import build_strategy_input_snapshot

    kwargs: Dict[str, Any] = {
        "topic": KANO_TITLE,
        "reason": KANO_REASON,
        "task_goal": KANO_TASK_GOAL,
        "content_angle": KANO_ANGLE,
        "tone": "由表达策略与任务决定",
        "audience": "对虚拟歌姬感兴趣的年轻人",
        "research_subject": "鹿乃（VTuber / 唱见）",
        "creator_experience": "",
        "audience_insights": "（材料）",
        "opportunity_summary": "（摘要）",
        "evidence_scope": "（证据范围）",
        "creation_goal": KANO_CREATION_GOAL,
    }
    kwargs.update(overrides)
    return build_strategy_input_snapshot(**kwargs)


def _render(snap: Dict[str, Any]) -> str:
    """按生产方式渲染 Strategy Prompt。"""
    from langchain_core.prompts import ChatPromptTemplate

    from app.services.direct_expression_strategy import _load_prompt

    vars_: Dict[str, Any] = dict(snap)
    vars_["has_creator_experience"] = "否"
    vars_["allow_fictional_experience"] = "是"
    vars_["format_instructions"] = "{JSON}"
    return ChatPromptTemplate.from_template(_load_prompt()).format(**vars_)


# ── 1. 创作目标不含研究要求 ───────────────────────────────────────────


def test_strategy_creation_goal_excludes_research_request():
    """创作目标不得含研究阶段的要求（区分/核实/查证…）。"""
    snap = _snapshot()
    cg = snap["creation_goal"]
    assert cg == KANO_CREATION_GOAL
    for marker in RESEARCH_MARKERS:
        assert marker not in cg, f"创作目标不应含研究要求词：{marker}"
    # 对照：旧总线 task_goal 确实含这些词（证明断言有效，不是空断言）
    assert "区分" in snap["task_goal"]


def test_strategy_creation_goal_distinct_from_task_goal():
    """创作目标与旧总线必须是两个不同的值，不得被 task_goal 顶替。"""
    snap = _snapshot()
    assert snap["creation_goal"] != snap["task_goal"]
    assert snap["creation_goal"] != ""


# ── 2. 创作目标不重复标题 ─────────────────────────────────────────────


def test_strategy_creation_goal_has_no_title_or_separator():
    """创作目标不含标题片段，也不含 resolve_final_creation_goal 的「｜」拼接符。"""
    snap = _snapshot()
    cg = snap["creation_goal"]
    assert "9999次循环" not in cg
    assert KANO_TITLE not in cg
    assert "｜" not in cg


def test_strategy_creation_goal_not_the_title_angle_concat():
    """infer_execution_goal 的「标题｜角度」拼接串不得进入 creation_goal。

    拼接串只允许出现在 inferred_execution_goal；creation_goal 保持用户承诺原值。
    """
    from app.services.writing_intent import infer_execution_goal

    concat = infer_execution_goal(
        confirmed_title=KANO_TITLE,
        confirmed_angle=KANO_ANGLE,
    )
    assert "｜" in concat  # 前提：确实是拼接串

    snap = _snapshot(creation_goal=KANO_CREATION_GOAL)
    assert snap["creation_goal"] != concat
    assert "｜" not in snap["creation_goal"]


def test_strategy_snapshot_keeps_inferred_execution_goal_separate():
    """P2-A：三类信息在 Strategy 快照中分轨。"""
    from app.services.writing_intent import infer_execution_goal

    inferred = infer_execution_goal(
        confirmed_title=KANO_TITLE,
        confirmed_angle=KANO_ANGLE,
    )
    snap = _snapshot(
        creation_goal="",
        inferred_execution_goal=inferred,
        content_angle=KANO_ANGLE,
    )
    assert snap["creation_goal"] == ""
    assert snap["inferred_execution_goal"] == inferred
    assert snap["content_angle"] == KANO_ANGLE
    assert snap["creation_goal"] != snap["inferred_execution_goal"]
    assert snap["creation_goal"] != snap["content_angle"]


# ── 3. Prompt 标签语义 ───────────────────────────────────────────────


def test_strategy_prompt_renders_creation_goal_line():
    """Prompt 的「创作目标…」行必须渲染 creation_goal，而不是 task_goal。"""
    rendered = _render(_snapshot())
    line = next(ln for ln in rendered.splitlines() if ln.startswith("创作目标"))
    assert KANO_CREATION_GOAL in line
    assert "区分平台上的粉丝安利" not in line


def test_strategy_prompt_marks_task_goal_as_background():
    """task_goal 保留可见，但必须明确降级为「非创作承诺」背景。"""
    rendered = _render(_snapshot())
    bg = next(ln for ln in rendered.splitlines() if ln.startswith("任务背景"))
    assert "非创作承诺" in bg
    # 背景行仍保留研究原文（信息不丢）
    assert "区分平台上的粉丝安利" in bg


def test_strategy_input_snapshot_has_creation_goal_key():
    """snapshot 必须含 creation_goal 键。"""
    snap = _snapshot()
    assert "creation_goal" in snap


def test_strategy_creation_goal_defaults_empty_keeps_legacy_callers():
    """新增参数必须带默认值，既有调用方不传也不报错。"""
    from app.services.direct_expression_strategy import build_strategy_input_snapshot

    snap = build_strategy_input_snapshot(
        topic="t",
        reason="r",
        task_goal="g",
        content_angle="a",
        tone="",
        audience="au",
        research_subject="s",
        creator_experience="",
        audience_insights="x",
        opportunity_summary="o",
    )
    assert snap["creation_goal"] == ""
    assert snap.get("inferred_execution_goal") == ""
    assert snap["task_goal"] == "g"


def test_strategy_prompt_renders_inferred_execution_goal_line():
    """Prompt 必须独立渲染推断执行目标，且不与创作目标混淆。"""
    inferred = "标题｜切入角度"
    rendered = _render(
        _snapshot(creation_goal="", inferred_execution_goal=inferred)
    )
    cg_line = next(ln for ln in rendered.splitlines() if ln.startswith("创作目标"))
    inf_line = next(
        ln for ln in rendered.splitlines() if ln.startswith("推断执行目标")
    )
    # 创作目标行可空；推断值只出现在推断行
    assert inferred not in cg_line
    assert inferred in inf_line
    assert "不得冒充用户承诺" in rendered


# ── 4. 不过度禁止：辨析类选题仍是合法创作目标 ────────────────────────


def test_legit_comparison_topic_may_still_plan_discussion():
    """守住「不过度禁止」这条线。

    当**创作目标本身**就是辨析官方与民间说法时，Strategy 侧不得把它拦下、
    也不得改写 —— 辨析本身是合法创作目标（见 ResearchBrief.creation_goal 字段说明）。
    """
    debunk_goal = "辨析『时之神殿直接送滑翔伞』是否属实"
    debunk_angle = "官方流程 vs 攻略说法对照"
    debunk_task_goal = "写一篇辟谣帖对照官方与攻略说法"

    snap = _snapshot(
        topic="王国之泪滑翔伞获取",
        reason=debunk_angle,
        task_goal=debunk_task_goal,
        content_angle=debunk_angle,
        creation_goal=debunk_goal,
    )
    cg = snap["creation_goal"]
    # 创作目标原样保留，未被改写、未被清空
    assert cg == debunk_goal
    assert "辨析" in cg

    rendered = _render(snap)
    line = next(ln for ln in rendered.splitlines() if ln.startswith("创作目标"))
    assert debunk_goal in line


def test_prompt_discipline_states_counterfactual_not_keyword():
    """Prompt 的职责边界纪律必须用反事实判据，而不是关键词黑名单。"""
    from app.services.direct_expression_strategy import _load_prompt

    prompt = _load_prompt()
    assert "5d. 创作目标 / 推断执行目标 / 内容切入" in prompt
    # 反事实判据
    assert "是否仍然完整" in prompt
    # 明确不禁止「自然呈现相关信息」
    assert "不禁止" in prompt
    # 不得写成关键词黑名单式的禁令
    assert "不得出现「单列一节" not in prompt


def test_shared_path_creation_goal_falls_back_to_angle_not_task_goal():
    """共享链路不传 creation_goal 时：creation_goal 保持空；角度进 inferred，不进承诺。

    守住：
      1. 不得把含研究要求的 task_goal 冒充创作目标；
      2. content_angle 不得静默写入 creation_goal（P2-A）。
    """
    from app.services.shared_creation_core import build_strategy_inputs

    inputs = build_strategy_inputs(
        topic="t",
        reason="r",
        task_goal="含研究要求：区分粉丝安利与官方信息",
        content_angle="干净的切入角度",
        tone="",
        audience="au",
    )
    assert inputs["creation_goal"] == ""
    assert inputs["inferred_execution_goal"] == "干净的切入角度"
    assert inputs["content_angle"] == "干净的切入角度"
    assert "区分" not in inputs["creation_goal"]
    assert "区分" not in inputs["inferred_execution_goal"]
    # task_goal 仍保留（信息不丢）
    assert "区分" in inputs["task_goal"]


# ── 5. Direct 链路接线 ───────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _stub_research_need_assessment(monkeypatch):
    """隔离外部调研判定这一真实 LLM 入口（仅直连链路的用例会走到）。

    本文件验证「创作目标」输入隔离语义，与调研判定无关；不隔离时
    `run_direct_content_pipeline` 会经 `build_writing_ammo` 触发真实 LLM 调用。
    """
    from app.models.external_facts import ResearchNeedAssessmentResult

    def fake_assess(*_a, **_kw):
        return ResearchNeedAssessmentResult(
            decision="SKIP", reason="test stub: no external research", ok=True
        )

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )


def test_direct_wires_clean_creation_goal_into_strategy(monkeypatch):
    """Direct 链路必须把干净创作目标传给 Strategy，而不是 task_goal。"""
    from app.services.direct import writer_service as dws

    captured: Dict[str, Any] = {}

    def _fake_decide(**kwargs: Any) -> Any:
        captured.update(kwargs)
        raise _StopStrategy()

    class _StopStrategy(Exception):
        pass

    monkeypatch.setattr(dws, "decide_expression_strategy", _fake_decide)
    monkeypatch.setattr(dws, "build_strategy_input_snapshot", dws.build_strategy_input_snapshot)

    from app.models.schemas import AgentRunRequest

    req = AgentRunRequest(
        audience="对虚拟歌姬感兴趣的年轻人",
        tone="",
        material_source="items",
        research_subject="鹿乃（VTuber / 唱见）",
        task_goal=KANO_TASK_GOAL,
        creation_goal=KANO_CREATION_GOAL,
        content_angle=KANO_ANGLE,
        selected_opportunity_snapshot={
            "title": KANO_TITLE,
            "angle": KANO_ANGLE,
            "why": KANO_REASON,
            "audience_need": KANO_ANGLE,
            "novelty": KANO_REASON,
        },
    )

    with pytest.raises(_StopStrategy):
        dws.run_direct_content_pipeline(req)

    cg = captured.get("creation_goal") or ""
    assert cg == KANO_CREATION_GOAL
    for marker in RESEARCH_MARKERS:
        assert marker not in cg
    # task_goal 仍作为背景传入（信息不丢）
    assert captured.get("task_goal") == KANO_TASK_GOAL
    # P2-A：确认角度独立；有明确承诺时不另造推断覆盖
    assert captured.get("content_angle") == KANO_ANGLE
    assert (captured.get("inferred_execution_goal") or "") == ""


def test_direct_empty_creation_goal_keeps_inferred_separate(monkeypatch):
    """P2-A 验收 A：creation_goal 空时仍为空；推断与角度分轨进入 Strategy。"""
    from app.services.direct import writer_service as dws

    captured: Dict[str, Any] = {}

    class _StopStrategy(Exception):
        pass

    def _fake_decide(**kwargs: Any) -> Any:
        captured.update(kwargs)
        raise _StopStrategy()

    monkeypatch.setattr(dws, "decide_expression_strategy", _fake_decide)

    from app.models.schemas import AgentRunRequest

    req = AgentRunRequest(
        audience="读者",
        tone="",
        material_source="items",
        research_subject="鹿乃（VTuber / 唱见）",
        task_goal=KANO_TASK_GOAL,
        creation_goal="",
        content_angle=KANO_ANGLE,
        selected_opportunity_snapshot={
            "title": KANO_TITLE,
            "angle": KANO_ANGLE,
            "why": KANO_REASON,
            "audience_need": KANO_ANGLE,
            "novelty": KANO_REASON,
        },
    )

    with pytest.raises(_StopStrategy):
        dws.run_direct_content_pipeline(req)

    assert captured.get("creation_goal") == ""
    assert (captured.get("inferred_execution_goal") or "") != ""
    assert captured.get("content_angle") == KANO_ANGLE
    assert "｜" in (captured.get("inferred_execution_goal") or "") or KANO_ANGLE in (
        captured.get("inferred_execution_goal") or ""
    )
