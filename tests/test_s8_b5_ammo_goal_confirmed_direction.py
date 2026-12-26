# -*- coding: utf-8 -*-
"""S8 批次 5 · B2 / C4：素材排序信号补 `confirmed_title` / `confirmed_angle`。

## 背景（实测证据 · 2026-12-01 走查）

`data/debug/runs/agent_20261201_233236_259c36/00_input_notes.json` 实测：

```
"ammo_goal": "《红楼梦》林黛玉人物分析 面向小红书读者做一篇林黛玉的人物分析笔记"
```

⚠️ **缺了 `confirmed_title`**（「为黛玉正名：敏感是清醒不是作」）
⇒ 素材相关排序的**主题分里没有用户真正敲定的方向**
⇒ 用户勾的笔记按「泛主题」排，而不是按「他要写的那个方向」排。

## 本文件锁住什么

1. `compose_ammo_goal()` **必须**纳入 `confirmed_title` / `confirmed_angle`
2. `_resolve_confirmed_direction()` **必须**从既有 `selected_opportunity_snapshot` 取
3. ⚠️ **不得**新增字段（复用既有快照）
4. ⚠️ **不得**解析 `aligned_intent_context` 文本（展示文本二次解析 ⇒ 脆）
5. ⚠️ `confirmed_title` **不得**改变「创作承诺」的语义（那是 `creation_goal`）
6. Direct 路径也必须接上

## 边界

- ⚠️ **不发真实 LLM 请求**（纯函数 + 桩）
- ⚠️ **不跑真实采集**
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── 1. compose_ammo_goal 必须纳入确认方向 ───────────────────────────


def test_confirmed_title_is_included():
    """🔴 核心回归：`confirmed_title` 必须进 `ammo_goal`。"""
    from app.services.writing_intent import compose_ammo_goal

    goal = compose_ammo_goal(
        research_subject="《红楼梦》林黛玉人物分析",
        task_goal="面向小红书读者做一篇林黛玉的人物分析笔记",
        confirmed_title="为黛玉正名：敏感是清醒不是作",
    )
    assert "为黛玉正名：敏感是清醒不是作" in goal, (
        "用户确认的标题必须参与素材排序信号"
    )


def test_confirmed_angle_is_included():
    """`confirmed_angle` 也必须进 `ammo_goal`。"""
    from app.services.writing_intent import compose_ammo_goal

    goal = compose_ammo_goal(
        research_subject="《红楼梦》林黛玉人物分析",
        confirmed_title="为黛玉正名",
        confirmed_angle="从「被网红人设带偏」切入，用原著细节翻案",
    )
    assert "从「被网红人设带偏」切入" in goal


def test_backward_compatible_when_no_confirmed_direction():
    """⚠️ 没有确认方向时**行为不变**（不引入新内容）。"""
    from app.services.writing_intent import compose_ammo_goal

    old = compose_ammo_goal(
        research_subject="主题",
        task_goal="目标",
        content_angle="角度",
    )
    assert old == "主题 目标 角度", f"行为变了：{old!r}"


def test_confirmed_title_replaces_content_angle_when_no_creation_goal():
    """⚠️ 确认标题**优先于** `content_angle`（它更贴近用户真正要写的）。"""
    from app.services.writing_intent import compose_ammo_goal

    goal = compose_ammo_goal(
        research_subject="主题",
        content_angle="旧角度",
        confirmed_title="确认标题",
    )
    assert "确认标题" in goal
    assert "旧角度" not in goal, "确认标题存在时不应再塞 content_angle（重复信号）"


def test_creation_goal_still_wins():
    """⚠️ `creation_goal` 仍是**最高优先级**的排序信号（B2.1 口径不变）。"""
    from app.services.writing_intent import compose_ammo_goal

    goal = compose_ammo_goal(
        research_subject="主题",
        creation_goal="最终承诺",
        content_angle="角度",
        confirmed_title="确认标题",
    )
    assert "最终承诺" in goal
    assert "确认标题" in goal, "确认方向仍然可以叠加（不替换承诺）"


def test_empty_confirmed_fields_do_not_add_whitespace():
    """空串不得产生多余空格。"""
    from app.services.writing_intent import compose_ammo_goal

    goal = compose_ammo_goal(
        research_subject="主题",
        task_goal="目标",
        confirmed_title="   ",
        confirmed_angle="",
    )
    assert goal == "主题 目标", f"多了空白：{goal!r}"


# ── 2. agent_service 的接线 ────────────────────────────────────────


def _req(**kwargs):
    from app.models.schemas import AgentRunRequest

    base: Dict[str, Any] = {
        "material_source": "demo_sample",
        "research_subject": "《红楼梦》林黛玉人物分析",
    }
    base.update(kwargs)
    return AgentRunRequest(**base)


def test_resolve_confirmed_direction_from_snapshot():
    """🔴 必须从 `selected_opportunity_snapshot` 取到确认方向。"""
    from app.services.agent_service import _resolve_confirmed_direction

    req = _req(
        selected_opportunity_snapshot={
            "index": 0,
            "title": "为黛玉正名：敏感是清醒不是作",
            "audience_need": "从「被网红人设带偏」切入",
        }
    )
    title, angle = _resolve_confirmed_direction(req)
    assert title == "为黛玉正名：敏感是清醒不是作"
    assert angle == "从「被网红人设带偏」切入"


def test_resolve_confirmed_direction_empty_without_snapshot():
    """没有快照 ⇒ 返回空串（不臆造方向）。"""
    from app.services.agent_service import _resolve_confirmed_direction

    req = _req()
    title, angle = _resolve_confirmed_direction(req)
    assert title == ""
    assert angle == ""


def test_agent_service_passes_confirmed_direction_to_ammo_goal():
    """🔴 `agent_service` 必须把确认方向**真的传进** `compose_ammo_goal(...)` 调用里。

    ⚠️ 只查「源码里出现过」不够 —— 可能是别处的字符串。
    ⇒ 必须**定位到那次调用**，检查它的实参。
    """
    import re

    src = (ROOT / "app" / "services" / "agent_service.py").read_text(encoding="utf-8")
    assert "_resolve_confirmed_direction(request)" in src, "必须调用确认方向解析"

    # ⚠️ 定位 `compose_ammo_goal(` 的**实参块**
    idx = src.index("ammo_goal = compose_ammo_goal(")
    # 实参从第一个 "(" 起，到配平的 ")" 止
    start = src.index("(", idx)
    depth = 0
    end = start
    for i in range(start, len(src)):
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    call_args = src[start : end + 1]

    assert "confirmed_title=confirmed_title" in call_args, (
        f"compose_ammo_goal 调用里必须传 confirmed_title，实际：{call_args[:300]}"
    )
    assert "confirmed_angle=confirmed_angle" in call_args, (
        f"compose_ammo_goal 调用里必须传 confirmed_angle，实际：{call_args[:300]}"
    )


# ── 3. 不得新增字段 / 不得解析展示文本 ─────────────────────────────


def test_no_new_schema_field_added():
    """⚠️ **不得**为 B2 新增请求字段（复用既有快照）。"""
    from app.models.schemas import AgentRunRequest

    fields = set(AgentRunRequest.model_fields.keys())
    assert "confirmed_title" not in fields, "不得新增 confirmed_title 字段"
    assert "confirmed_angle" not in fields, "不得新增 confirmed_angle 字段"


def test_not_parsing_aligned_intent_text():
    """⚠️ **不得**解析 `aligned_intent_context` 文本（展示文本二次解析 ⇒ 脆）。"""
    import re

    src = (ROOT / "app" / "services" / "agent_service.py").read_text(encoding="utf-8")
    fn_start = src.index("def _resolve_confirmed_direction")
    fn = src[fn_start:]
    fn = fn[: fn.index("\ndef ")]
    # ⚠️ 去掉 docstring 与注释（文档里提到 ≠ 代码里解析）
    code = re.sub(r'"""[\s\S]*?"""', "", fn)
    code = "\n".join(l for l in code.splitlines() if not l.strip().startswith("#"))
    assert "aligned_intent_context" not in code, (
        "确认方向必须来自结构化快照，不得解析展示文本"
    )
    assert "敲定方向" not in code, "不得用中文标签反解展示文本"


# ── 4. Direct 路径也接上 ───────────────────────────────────────────


def test_direct_writer_service_passes_confirmed_direction():
    """🔴 Direct 路径也必须接上（否则两条路径口径不一致）。"""
    import re

    src = (ROOT / "app" / "services" / "direct/writer_service.py").read_text(
        encoding="utf-8"
    )
    idx = src.index("ammo_goal = compose_ammo_goal(")
    start = src.index("(", idx)
    depth = 0
    end = start
    for i in range(start, len(src)):
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    call_args = src[start : end + 1]

    assert "confirmed_title=" in call_args, (
        f"Direct 的 compose_ammo_goal 调用里必须传 confirmed_title：{call_args[:300]}"
    )
    assert "confirmed_angle=" in call_args, (
        f"Direct 的 compose_ammo_goal 调用里必须传 confirmed_angle：{call_args[:300]}"
    )


def test_direct_uses_existing_confirmed_fields():
    """⚠️ Direct 必须**复用**既有 `_confirmed_snapshot_fields`（不另立一套判定）。"""
    src = (ROOT / "app" / "services" / "direct/writer_service.py").read_text(
        encoding="utf-8"
    )
    idx = src.index("ammo_goal = compose_ammo_goal")
    window = src[max(0, idx - 700) : idx + 700]
    assert "confirmed_fields" in window, "必须复用既有 _confirmed_snapshot_fields"


# ── 5. 语义边界：不得升格为「创作承诺」 ────────────────────────────


def test_confirmed_direction_does_not_become_creation_goal():
    """⚠️ 确认方向**不得**被当作创作承诺（`creation_goal` 语义独有）。"""
    from app.services.writing_intent import compose_ammo_goal, format_task_context

    # ⚠️ `compose_ammo_goal` 只是排序信号 ⇒ 不应改写 creation_goal
    goal = compose_ammo_goal(
        research_subject="主题",
        confirmed_title="确认标题",
    )
    assert goal == "主题 确认标题"

    # ⚠️ `format_task_context` **没有** `confirmed_title` 参数
    #    ⇒ 确认方向无法经它进入「创作目标」行
    import inspect

    params = set(inspect.signature(format_task_context).parameters.keys())
    assert "confirmed_title" not in params, (
        "format_task_context 不得接收 confirmed_title（会升格为创作承诺语义）"
    )
    assert "confirmed_angle" not in params

    # ⚠️ creation_goal 为空 ⇒ **不得**输出「创作目标」行
    ctx = format_task_context(
        research_subject="主题",
        creation_goal="",
    )
    assert "创作目标" not in ctx, "creation_goal 为空时不得输出「创作目标」行"


def test_sorting_actually_uses_confirmed_direction():
    """🔴 端到端：确认方向**真的改变**素材排序结果。

    ⚠️ 构造：主题与受众都对两篇**无差别** ⇒ 排序只能由确认方向决定。
    ⚠️ 无确认方向时按输入序（不相关内容在前）；有确认方向时相关内容必须上浮。
    """
    from app.models.schemas import NoteItem
    from app.services.writing_ammo import rank_notes_for_ammo
    from app.services.writing_intent import compose_ammo_goal

    relevant = NoteItem(
        title="为黛玉正名：敏感是清醒不是作",
        content="黛玉的敏感不是作，是清醒",
        url="https://www.xiaohongshu.com/explore/aaa",
    )
    irrelevant = NoteItem(
        title="周末做的提拉米苏",
        content="马斯卡彭、咖啡液、淡奶油，比例很重要",
        url="https://www.xiaohongshu.com/explore/bbb",
    )

    goal_with = compose_ammo_goal(
        research_subject="泛主题",
        confirmed_title="为黛玉正名：敏感是清醒不是作",
    )
    goal_without = compose_ammo_goal(research_subject="泛主题")

    # ⚠️ **不相关内容放在前面** ⇒ 无确认方向时它排第一
    ranked_without = rank_notes_for_ammo(
        [irrelevant, relevant], audience="", goal=goal_without
    )
    assert ranked_without[0][1].title == "周末做的提拉米苏", (
        "前提不成立：无确认方向时不相关内容排头（测试构造有问题）"
    )

    ranked_with = rank_notes_for_ammo(
        [irrelevant, relevant], audience="", goal=goal_with
    )
    assert ranked_with[0][1].title == "为黛玉正名：敏感是清醒不是作", (
        f"确认方向应把相关笔记排到前面，实际排头是 {ranked_with[0][1].title!r}"
    )
