"""
洞察聊天服务（模块 C · P4）。

## 定位

洞察路径的**多轮对话** —— 对应创作路径的 `material_chat_service`。

## ⚠️ 为什么**不直接复用** `material_chat_service`

| 机制 | 创作 | 洞察 |
|---|---|---|
| 结果容器 | `research_topics` | **`report_layer.json`**（新研究报告） |
| 状态块 | `research_state_block` | **`insight_state_block`**（本模块用） |
| 对话产出 | `intent_pack_patch`（`confirmed_title` / `confirmed_angle`） | ⛔ **不产出任何创作方向** |
| 补采建议 | `intent_pack.targeted_keywords` | **`insight_supplement`**（独立字段） |
| 人设 | 「内容军师」 | 「帮用户看清一个领域的研究助手」 |

⇒ **复用中立机制**（材料加载、上下文装配、证据下钻），**不复用创作语义**。

## ⛔ 写入约束（硬闸 · 服务端强制）

本模块**只**写：

- `session.messages`（对话流水）
- `session.insight_supplement`（洞察专属补采建议）

**绝不**写：`intent_pack` / `selected_opportunity` / `research_findings_selection` /
`material_selection` / `confirmed_title` / `confirmed_angle` / `handoff` 等任何创作字段。

⚠️ 写入侧另有**存储层守卫**（`session_store.patch_session` 按 `research_path` 拦截），
本模块的约束是**第一道**（业务层），守卫是**第二道**（结构层）—— 双保险。

## ⚠️ 上下文装配（A4）

⚠️ **不使用** `conversation_memory.assemble_conversation_context` ——
它 → `build_tag_block` 是**纯创作口径**（注入 `创作目标` / `题材` / `角度`，
且「研究状态」读**创作容器** `research_topics` ⇒ 即使洞察报告已生成也会说
「尚无研究发现」，与状态块**直接矛盾**）。

⇒ 改用 `insight_context.assemble_insight_context`（**洞察专属**装配，
只复用中立的纯工具：消息可见集 / 用户原话全集 / 截断）。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, ValidationError

from app.core.config import settings

logger = logging.getLogger(__name__)


class InsightChatLLMResult(BaseModel):
    """洞察对话的模型输出契约。

    ⚠️ **刻意不含** `intent_pack_patch` —— 洞察不产出创作方向。
    """

    assistant_reply: str = Field(..., min_length=1)
    # 洞察专属：是否建议补采（关键词写 `insight_supplement`，不写 `intent_pack`）
    need_supplement: bool = False
    supplement_keywords: List[str] = Field(default_factory=list)
    supplement_reason: str = ""


def _load_prompt() -> str:
    return Path("app/prompts/insight_chat_prompt.txt").read_text(encoding="utf-8")


def _build_llm() -> ChatOpenAI:
    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": 0.55,
        "api_key": settings.openai_api_key or "empty",
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _brief_summary(brief: Optional[Dict[str, Any]]) -> str:
    """Brief 摘要（**只取洞察相关字段**）。

    ⚠️ **不取** `creation_goal`（创作目标）—— 洞察没有创作交付。
    """
    if not brief or not isinstance(brief, dict):
        return "（尚无 Brief）"
    bits = []
    for k, label in (
        ("subject", "主题"),
        ("task_goal", "研究问题"),
        ("research_request", "研究请求"),
    ):
        v = str(brief.get(k) or "").strip()
        if v:
            bits.append(f"{label}={v}")
    kws = [str(x).strip() for x in (brief.get("search_keywords") or []) if str(x).strip()]
    if kws:
        bits.append("检索词=" + "、".join(kws[:6]))
    return "；".join(bits) if bits else "（Brief 字段为空）"


def _materials_block(session: Dict[str, Any], max_notes: int = 12) -> str:
    """洞察材料块（**复用**既有加载与块构造，不复制）。

    ⚠️ 用 `insight_materials_block.build_insight_materials_block`（洞察专属块，
    含 `author`）⇒ 与洞察综合 Prompt 的材料口径**完全一致**。
    """
    from app.services.material.insight_materials_block import (
        build_insight_materials_block,
    )
    from app.services.research.research_topics_service import (
        _load_materials,
        resolve_material_note_ids,
    )

    note_ids = resolve_material_note_ids(session)
    if not note_ids:
        return "（当前会话尚无可解析的笔记）"
    try:
        works, singles, _failed = _load_materials(note_ids[:max_notes])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[insight_chat] 材料加载失败: %s", exc)
        return "（材料加载失败）"
    if not works:
        return "（当前会话尚无可解析的笔记）"
    try:
        return build_insight_materials_block(works, singles)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[insight_chat] 材料块构造失败: %s", exc)
        return "（材料块构造失败）"


def _supplement_keywords(user_message: str) -> List[str]:
    """从用户消息里提「用户自己指定的补采方向」（短词，2~4 个）。

    ⚠️ 只取**明确出现**的短语，不猜、不扩写。
    """
    import re

    text = (user_message or "").strip()
    if not text:
        return []
    out: List[str] = []
    for m in re.finditer(r"[「『\"']([^」』\"']{2,12})[」』\"']", text):
        w = m.group(1).strip()
        if w and w not in out:
            out.append(w)
        if len(out) >= 4:
            break
    return out


def run_insight_chat(
    *,
    session: Dict[str, Any],
    user_message: str,
    conversation_context: Optional[str] = None,
) -> InsightChatLLMResult:
    """执行一轮洞察对话。

    ## 返回

    `InsightChatLLMResult`（**不含**任何创作方向字段）。

    ## ⚠️ 读取来源（只读）

    - 新研究报告 `report_layer.json`（经 `session.report_run_id` 定位，唯一权威结论来源）
    - `session.research_brief` —— 研究问题
    - `session.material_refs` —— 原始材料
    """
    from app.services.research.insight_context import (
        assemble_insight_context,
    )
    from app.services.research.insight_state_block import (
        build_insight_state_block,
    )

    message = (user_message or "").strip()
    if not message:
        raise ValueError("empty_user_message")

    brief = session.get("research_brief")
    brief_summary = _brief_summary(brief if isinstance(brief, dict) else None)

    # ⚠️ 洞察状态块读新研究报告 `report_layer.json`（不是 `research_topics`）
    insight_state = build_insight_state_block(session)

    materials_block = _materials_block(session)

    # ⚠️ 模块 C · P4 · A4：**洞察专属**上下文装配。
    #    ⛔ **不**用 `assemble_conversation_context` —— 它 → `build_tag_block`
    #    是纯创作口径（会注入 `创作目标` / `题材` / `角度`，
    #    且「研究状态」读的是**创作容器** `research_topics`
    #    ⇒ 即使洞察报告已生成也会说「尚无研究发现」，与状态块矛盾）。
    assembled = assemble_insight_context(
        session,
        exclude_user_text=message,
        assistant_policy="recent_full",
    )
    ctx = (assembled or "").strip() or (conversation_context or "").strip() or "（无）"

    try:
        parser = PydanticOutputParser(pydantic_object=InsightChatLLMResult)
        prompt = ChatPromptTemplate.from_template(_load_prompt())
        chain = prompt | _build_llm() | parser
        result: InsightChatLLMResult = chain.invoke(
            {
                "brief_summary": brief_summary,
                "materials_block": materials_block,
                "conversation_context": ctx,
                "insight_state": insight_state,
                "user_message": message,
                "format_instructions": parser.get_format_instructions(),
            }
        )
    except ValidationError as exc:
        raise ValueError(f"insight_chat_invalid_output: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"insight_chat_failed: {exc}") from exc

    # ── 后处理：补采关键词的**唯一来源是用户原话** ──────────────────
    # ⚠️ 模型给的关键词可能被编造 ⇒ 只在**用户消息里明确出现**时采纳，
    #    否则退回用户原话里提取引号短语。
    if result.need_supplement:
        raw = [str(x).strip() for x in (result.supplement_keywords or []) if str(x).strip()]
        from_msg = [w for w in raw if w and w in message]
        if from_msg:
            result.supplement_keywords = from_msg[:4]
        else:
            result.supplement_keywords = _supplement_keywords(message)[:4]
    else:
        result.supplement_keywords = []

    result.assistant_reply = (result.assistant_reply or "").strip()
    if not result.assistant_reply:
        raise ValueError("insight_chat_empty_reply")
    return result


__all__ = [
    "InsightChatLLMResult",
    "run_insight_chat",
]
