# -*- coding: utf-8 -*-
"""S8 批次 4.5 · M2-a：方向承诺 / 写稿就绪 —— **两个独立状态**。

## 背景

批次 4.5 计划 §4.2.1 记录的状态混用：

> 原文 §4.2 曾写「`showGoWrite` 改为「有已选方向」」——
> 这与 §5.1「第一轮点选方向后出口③仍不可用」**直接矛盾**。

**代码核实**：`hasCreationCommitForWrite()` **本来就已含 `selected_opportunity.title`**
⇒ 用户点完方向，创作承诺立刻成立
⇒ 若拿它当写稿门禁，**第一轮就能交付写稿**。

## 本文件覆盖

- 两个状态**分离**：方向承诺 ≠ 写稿就绪
- 写稿就绪**绑定**当前任务 + 当前方向
- 换方向 / 换任务 ⇒ 旧标记失效
- **不要求用户勾选 Findings**（总计划不变量）

## ⚠️ 与批次 4.5 · M1 的边界

本文件**只测状态判定**，不测「第二轮是否真的被触发」——
那是 M2-e 的范围。

## ⚠️ 2026-12-01 合并调整

`direction_commit.py` 已并入 `creation_commit.py` ⇒ 本文件统一用 `cc`。

⚠️ **两个死代码函数被删除**（生产代码调用数为 0）：
- `has_direction_commit()` ⇒ 对应断言改为直接测 `direction_of()`
  （「只认 IntentPack」这条口径由 `direction_of` 保证）
- `invalidate_deep_dive_on_direction_change()` ⇒ 对应两个用例**删除**
  （该逻辑实际由 `is_write_ready` 的 `stale_direction` 分支承担）
"""

from __future__ import annotations

import pytest

from app.services.research import creation_commit as cc


def _session(
    *,
    direction: str = "",
    task_id: str = "T1",
    commit_task_id: str = "",
    deep_dive: dict | None = None,
    brief_goal: str = "",
) -> dict:
    """构造一个 session（只填与本测试相关的字段）。"""
    pack = {}
    if direction:
        pack["confirmed_title"] = direction
        if commit_task_id is not None:
            pack["creation_commit_task_id"] = commit_task_id or task_id
    sess = {
        "research_brief": {"subject": "主题"},
        "intent_pack": pack,
        "research_task_id": task_id,
        "research_authorization": {"granted": True, "task_id": task_id},
    }
    if brief_goal:
        sess["research_brief"]["creation_goal"] = brief_goal
    if deep_dive is not None:
        sess["deep_dive"] = deep_dive
    return sess


# ══ ① 方向已承诺 ══════════════════════════════════════════════════════


def test_direction_requires_intent_pack():
    """方向**只**认 IntentPack 的 confirmed_title / confirmed_angle。"""
    assert cc.direction_of(_session(direction="角色动机分析")) == "角色动机分析"
    assert cc.direction_of(_session()) == ""


def test_direction_ignores_brief_creation_goal():
    """⚠️ `brief.creation_goal` **不算**「方向已承诺」。

    理由：那是「用户一开始就说明了创作意图」（任务起点），
    不是「用户在方向卡上点选了某个方向」⇒ 方向这一环仍然缺失。
    """
    sess = _session(brief_goal="写一篇对比评测")
    assert cc.direction_of(sess) == ""


def test_direction_ignores_selected_opportunity():
    """⚠️ `selected_opportunity.title` **不算**「方向已承诺」。

    理由：那是旧机会卡的 session 级残留字段
    （机会卡 Preview 入口已于 2026-11-08 下线），
    它可能是**上一轮任务**的方向。
    """
    sess = _session()
    sess["selected_opportunity"] = {"title": "旧方向", "snapshot": {"title": "旧方向"}}
    assert cc.direction_of(sess) == ""


def test_direction_falls_back_to_confirmed_angle():
    """没有 title 时回退到 angle。"""
    sess = _session()
    sess["intent_pack"]["confirmed_angle"] = "体验向"
    assert cc.direction_of(sess) == "体验向"


# ══ ② 写稿已就绪 ══════════════════════════════════════════════════════


def test_write_ready_requires_deep_dive():
    """⚠️ 核心：选了方向**但第二轮没做** ⇒ **不就绪**。"""
    sess = _session(direction="角色动机分析")
    ok, reason = cc.is_write_ready(sess)
    assert ok is False
    assert reason == "no_deep_dive"


def test_write_ready_requires_direction():
    """没选方向 ⇒ `no_direction`。"""
    sess = _session()
    ok, reason = cc.is_write_ready(sess)
    assert ok is False
    assert reason == "no_direction"


def test_write_ready_ok_after_second_round():
    """第二轮完成（标记绑定当前任务 + 当前方向）⇒ 就绪。"""
    sess = _session(
        direction="角色动机分析",
        deep_dive={
            "task_id": "T1",
            "direction": "角色动机分析",
            "result_version": "v1",
            "completed_at": "2026-11-30T00:00:00+00:00",
        },
    )
    ok, reason = cc.is_write_ready(sess)
    assert ok is True
    assert reason == "ok"


def test_write_ready_stale_when_direction_changed():
    """⚠️ **换方向** ⇒ 旧标记失效（不能继续授权写稿）。"""
    sess = _session(
        direction="新方向",
        deep_dive={
            "task_id": "T1",
            "direction": "旧方向",
            "result_version": "v1",
        },
    )
    ok, reason = cc.is_write_ready(sess)
    assert ok is False
    assert reason == "stale_direction"


def test_write_ready_stale_when_task_changed():
    """⚠️ **换任务**（启动新一轮研究）⇒ 旧标记失效。"""
    sess = _session(
        direction="角色动机分析",
        task_id="T2",
        deep_dive={
            "task_id": "T1",
            "direction": "角色动机分析",
            "result_version": "v1",
        },
    )
    ok, reason = cc.is_write_ready(sess)
    assert ok is False
    assert reason == "stale_task"


def test_write_ready_does_not_require_accepted_findings():
    """⚠️ **不要求用户勾选 Findings**（总计划不变量）。

    「确认发现 ≠ 决定以它为题写稿」
    ⇒ 没有 accepted findings 也必须能进 Writer。
    """
    sess = _session(
        direction="角色动机分析",
        deep_dive={
            "task_id": "T1",
            "direction": "角色动机分析",
            "result_version": "v1",
        },
    )
    # 明确：没有任何 findings 选择
    sess["research_findings_selection"] = None
    sess["research_topics"] = {"findings": []}

    ok, reason = cc.is_write_ready(sess)
    assert ok is True, "写稿资格不应依赖 Findings 勾选"
    assert reason == "ok"


# ══ ③ resolve_write_readiness（后端权威口径）══════════════════════════


def test_resolve_write_readiness_no_direction():
    """后端口径：没选方向 ⇒ `no_direction`。"""
    sess = _session(brief_goal="写一篇对比评测")
    ok, reason = cc.resolve_write_readiness(sess)
    assert ok is False
    assert reason == "no_direction"


def test_resolve_write_readiness_pending():
    """选了方向但第二轮没做 ⇒ `no_deep_dive`。"""
    sess = _session(direction="角色动机分析")
    ok, reason = cc.resolve_write_readiness(sess)
    assert ok is False
    assert reason == "no_deep_dive"


def test_resolve_write_readiness_ok():
    """第二轮完成 ⇒ 就绪。"""
    sess = _session(
        direction="角色动机分析",
        deep_dive={
            "task_id": "T1",
            "direction": "角色动机分析",
            "result_version": "v1",
        },
    )
    ok, reason = cc.resolve_write_readiness(sess)
    assert ok is True
    assert reason == "ok"


def test_resolve_creation_commit_semantics_unchanged():
    """⚠️ **M2-a 不改变 `resolve_creation_commit` 的既有语义**。

    它回答的是「承诺是不是当前任务的」，
    **不**回答「方向选没选」「第二轮做没做」⇒ 两个维度必须分开。
    """
    # 旧行为：只有 Brief 的 creation_goal ⇒ 天然属于当前任务
    sess = _session(brief_goal="写一篇对比评测")
    ok, reason = cc.resolve_creation_commit(sess)
    assert ok is True
    assert reason == "ok"

    # 旧行为：确认方向但未绑定任务 ⇒ unknown_task
    sess = _session(direction="标题", commit_task_id=None)
    sess["intent_pack"].pop("creation_commit_task_id", None)
    ok, reason = cc.resolve_creation_commit(sess)
    assert ok is False
    assert reason == "unknown_task"

    # 旧行为：绑定在别的任务 ⇒ stale_commitment
    sess = _session(direction="标题", task_id="T2", commit_task_id="T1")
    ok, reason = cc.resolve_creation_commit(sess)
    assert ok is False
    assert reason == "stale_commitment"


def test_write_readiness_respects_commit_ownership():
    """⚠️ 承诺归属无效时，写稿就绪也必须无效（不能只查 deep_dive）。"""
    sess = _session(
        direction="角色动机分析",
        task_id="T2",
        commit_task_id="T1",
        deep_dive={
            "task_id": "T1",
            "direction": "角色动机分析",
            "result_version": "v1",
        },
    )
    ok, reason = cc.resolve_write_readiness(sess)
    assert ok is False
    assert reason in ("stale_commitment", "stale_task")


# ══ ④ 标记构造 ════════════════════════════════════════════════════════


def test_mark_deep_dive_done_shape():
    """标记结构必须包含绑定字段（任务 + 方向）。"""
    mark = cc.mark_deep_dive_done(
        task_id="T1",
        direction="角色动机分析",
        result_version="v1",
        completed_at="2026-11-30T00:00:00+00:00",
    )
    assert mark["task_id"] == "T1"
    assert mark["direction"] == "角色动机分析"
    assert mark["result_version"] == "v1"
    assert mark["completed_at"]
