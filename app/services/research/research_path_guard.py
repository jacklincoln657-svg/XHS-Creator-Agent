"""模块 C · 研究路径守卫（服务端强制）。

## 为什么必须有服务端守卫

⚠️ 前端也会注入创作参考档案：`topic_research_core.js` 的 `scopeBodyFromLatest`
从 `localStorage['xhs_creator_reference']` 读 `profile_id`，
塞进 `creator_reference_profile_id` 发给 `/local-crawl/previews`。

⇒ **前端不可信** —— 洞察链路必须由**服务端**强制剥掉创作参考档案。

## 决策 6 的边界

洞察模式**不挂**账号创作参考档案。理由（v3.1 §4.1-2）：
- 参考档案会注入**扩词**与**排序偏置**（`retrieval_policy.py:139`），
  让检索**偏向该创作者擅长的领域** ⇒ 洞察的「用户反馈」会被「该创作者的关注点」污染。
- 洞察要回答的是「这个领域里**用户**在关注什么」，
  而参考档案回答的是「**这个创作者**该写什么」⇒ **对标物不同**。

## ⚠️ 零回归要求

- 创作路径（`research_path="creation"`）⇒ **完全不动**，
  连 `scope_fingerprint` 都**不得变化**（否则旧 preview 全部失配 ⇒ 400）。
- 本模块**只**在 `insight` 路径生效。
"""
from __future__ import annotations

from typing import Any, Optional

# ── 洞察路径下必须清空的「创作侧」上下文字段 ──────────────────────────────
# ⚠️ **P2 · 2.0a 决定**：CreatorMemory **也**在洞察路径强制关闭。
#
# 核查结论（追踪 `use_creator_memory` 的完整链路）：
#   `use_creator_memory=True`
#     → `intent_analyzer._attach_creator_memory_context`（`intent_analyzer.py:517`）
#     → 写入 `brief.creator_memory_context`
#     → 随 brief 落盘进 preview
#     → ① `material_gate._brief_block` 的 5 字段之一 ⇒ **影响材料筛选**
#        `material_chat_service.py:173` 交给 LLM ⇒ **影响素材讨论**
#
# ⚠️ 它**不进**综合 Prompt（`_brief_block` 的 5 字段里没有它）⇒ 不直接影响 findings；
#    但它直接影响 **材料筛选** ⇒ **决定了洞察能看到哪些材料** ⇒ 与
#    `creator_reference_profile_id` 是**同一类污染**（都引入创作者自身信息）。
#
# ⇒ 第一版洞察**默认完全不使用** CreatorMemory，由**服务端强制关闭**。
# ⇒ 创作路径 ⇒ **一个字节都不动**（`use_creator_memory` 保持 False ⇒ 本就不注入）。
INSIGHT_STRIPPED_FIELDS = (
    "creator_reference_profile_id",
    "creator_reference_version",
)

# ⚠️ CreatorMemory 三件套（`bool` + 两个 id 列表）。
# ⚠️ `use_creator_memory` 是 `bool` ⇒ 剥离值必须是 `False`（不能是 `None`，
#    否则 pydantic 校验失败）。
INSIGHT_STRIPPED_MEMORY_FIELDS = (
    "use_creator_memory",
    "selected_memory_ids",
    "current_direction_ids",
)

# 各字段剥离后的目标值（`bool` ⇒ False；`Optional[List]` ⇒ None）
_STRIP_VALUES = {
    "use_creator_memory": False,
    "selected_memory_ids": None,
    "current_direction_ids": None,
}


def is_insight_path(request: Any) -> bool:
    """判断一个请求对象是否属于洞察路径。"""
    path = str(getattr(request, "research_path", "") or "").strip().lower()
    return path == "insight"


def strip_creation_context(request: Any) -> Any:
    """洞察路径 ⇒ 剥掉创作参考档案与 CreatorMemory；创作路径 ⇒ **原样返回**。

    ⚠️ 原地修改传入对象（`SearchCrawlRequest` / `CrawlRunCreateRequest` 均为可变模型）。
    ⚠️ 创作路径**不做任何赋值** ⇒ 指纹与行为完全不变。
    """
    if not is_insight_path(request):
        return request
    for field in INSIGHT_STRIPPED_FIELDS:
        if hasattr(request, field):
            setattr(request, field, None)
    for field in INSIGHT_STRIPPED_MEMORY_FIELDS:
        if hasattr(request, field):
            setattr(request, field, _STRIP_VALUES.get(field))
    return request


def strip_creation_context_dict(data: Any) -> Any:
    """洞察路径 ⇒ 剥掉创作参考档案与 CreatorMemory（对 dict / model_dump 结果）。

    ⚠️ 用于 `SearchCrawlRequest.model_validate(data)` 之前的重建路径。
    """
    if not isinstance(data, dict):
        return data
    path = str(data.get("research_path") or "").strip().lower()
    if path != "insight":
        return data
    for field in INSIGHT_STRIPPED_FIELDS:
        if field in data:
            data[field] = None
    for field in INSIGHT_STRIPPED_MEMORY_FIELDS:
        if field in data:
            data[field] = _STRIP_VALUES.get(field)
    return data


# ── brief 内的 CreatorMemory 痕迹（P2 · 2.0a）───────────────────────────────
#
# ⚠️ **为什么还要清 brief**：`research_topics_service._brief_of(session)` 读的是
#    **已持久化**的 brief ⇒ 其中**可能已经带着**注入好的 `creator_memory_context`
#    （注入发生在 `intent_analyzer._attach_creator_memory_context`，
#    写回 brief 后随 preview / session 落盘）。
#    ⇒ 只清 request 上的开关**不够** —— 已被注入的上下文会照样进材料筛选。
#
# ⚠️ 洞察路径 ⇒ 一律清空（不注入、不保留）。
#
# ⚠️ **路径由调用方显式传入** —— brief 自身**不带** `research_path` 字段，
#    靠字段猜路径会出错。

INSIGHT_STRIPPED_BRIEF_FIELDS = (
    "creator_memory_context",
    "creator_memory_ids",
)


def strip_brief_creation_context(brief: Any, *, research_path: Optional[str]) -> Any:
    """洞察路径 ⇒ 清空 brief 里的 CreatorMemory 痕迹；创作路径 ⇒ **原样返回**。

    ⚠️ 支持 `ResearchBrief` 模型与 dict 两种形态。
    ⚠️ `research_path` **必须由调用方显式给出**（brief 不含此字段）。
    """
    if brief is None:
        return brief
    if str(research_path or "").strip().lower() != "insight":
        return brief
    if isinstance(brief, dict):
        for field in INSIGHT_STRIPPED_BRIEF_FIELDS:
            if field in brief:
                brief[field] = "" if field == "creator_memory_context" else []
        return brief
    update = {}
    for field in INSIGHT_STRIPPED_BRIEF_FIELDS:
        if hasattr(brief, field):
            update[field] = "" if field == "creator_memory_context" else []
    if not update:
        return brief
    try:
        return brief.model_copy(update=update)
    except Exception:
        return brief
