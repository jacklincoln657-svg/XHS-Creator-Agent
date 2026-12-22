"""Module B 的 LLM 构造入口。

集中一处，避免各分析服务重复实现，也避免服务之间产生循环导入
（单篇语义服务与账号综合服务都要用 LLM）。
"""

from __future__ import annotations

from langchain_openai import ChatOpenAI

from app.core.config import settings


def build_llm(*, temperature: float = 0.2) -> ChatOpenAI:
    """按当前配置构造 ChatOpenAI。

    - 内容结构分析用低 temperature（0.1），要求归纳稳定；
    - 评论信号分类同样低温度（0.1），要求分类可复现。
    """
    kwargs = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)
