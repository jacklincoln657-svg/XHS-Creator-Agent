# -*- coding: utf-8 -*-
"""S8 批次 1 收尾：do_not_say 的截断行为。

## 上游约束核实结论（批次 1 收尾时实测）

| 字段 | 上游是否有可靠条数约束 | 截断是否可接受 |
|---|---|---|
| `holds` | ✅ 有 —— digest Prompt 明确写「1～2 点」 | `holds[:2]` **有据** |
| `do_not_say` | ❌ **没有** —— Pydantic 字段是无 `max_length` 的 `List[str]`，digest Prompt 未规定条数 | 任何 `[:N]` 都是**擅自设限** |

⇒ 原 `skip[:6]` 与中间版 `skip[:12]` 都会**静默丢弃**靠后的禁用项。
   按「无可靠上游约束就不截断」处理：`do_not_say` **完整传递**。
"""
from __future__ import annotations

from app.services.research.material_chat_service import (
    ThoughtDigest,
    format_thought_digest,
)


def _digest(**kw) -> ThoughtDigest:
    base = {
        "user_point": "用户这轮问了什么",
        "holds": ["a", "b", "c"],
        "thin": "",
        "say_one_thing": "先说这句",
        "do_not_say": [],
    }
    base.update(kw)
    return ThoughtDigest(**base)


def test_do_not_say_is_not_truncated_at_twelve():
    """⚠️ 上游无条数约束 ⇒ 不得静默丢弃第 13 项之后的内容。"""
    items = [f"禁用项{i}" for i in range(1, 21)]
    text = format_thought_digest(_digest(do_not_say=items))
    for it in items:
        assert it in text, f"{it} 被静默丢弃了"


def test_do_not_say_sixteen_items_all_present():
    """回归点：16 项（超过曾经的 12 上限）必须全部进入 Prompt。"""
    items = [f"X{i}" for i in range(16)]
    text = format_thought_digest(_digest(do_not_say=items))
    assert sum(1 for i in range(16) if f"X{i}" in text) == 16


def test_holds_still_bounded_to_two():
    """`holds` 的 `[:2]` **有**上游依据（Prompt 写「1～2 点」）⇒ 保留。"""
    text = format_thought_digest(_digest(holds=["H1", "H2", "H3"]))
    assert "H1" in text and "H2" in text
    assert "H3" not in text


def test_empty_do_not_say_keeps_fallback():
    text = format_thought_digest(_digest(do_not_say=[]))
    assert "别念：" in text
    assert "Brief 分类名" in text


def test_blank_items_are_filtered():
    """空串/空白项不应占用位置。"""
    text = format_thought_digest(_digest(do_not_say=["  ", "真实禁用项", ""]))
    assert "真实禁用项" in text
