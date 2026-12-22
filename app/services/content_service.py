from pathlib import Path
from typing import Optional

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import PydanticOutputParser
from langchain_openai import ChatOpenAI

from app.core.config import settings
from app.models.schemas import (
    ContentGenerateRequest,
    ContentGenerateResponse,
)

DEFAULT_CONTENT_PROMPT_PATH = "app/prompts/content_generation_prompt.txt"
# 唯一正文 Prompt 基线。Direct / assisted / content API / MCP 全部读这一份；
# 入口差异通过 task_context（表达策略块 / 机会块 / 经历块 / tone）传递，不复制 Writer Prompt。
_PROMPTS_DIR = Path("app/prompts").resolve()


def resolve_prompt_template_path(path: Optional[str] = None) -> Path:
    """将可选 Prompt 路径解析为 app/prompts/ 下的安全绝对路径。

    - None / 空白 → 全局默认 content_generation_prompt.txt
    - 必须落在 app/prompts/ 目录内（拒绝 .. 与目录外路径）
    - 文件必须存在
    """
    raw = (path or "").strip() or DEFAULT_CONTENT_PROMPT_PATH
    candidate = Path(raw)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = Path(raw).resolve()
    try:
        resolved.relative_to(_PROMPTS_DIR)
    except ValueError as e:
        raise ValueError(
            f"prompt_template_path must be under app/prompts/: got {raw!r}"
        ) from e
    if not resolved.is_file():
        raise FileNotFoundError(f"content prompt not found (no fallback): {resolved}")
    return resolved


def load_prompt_template(path: Optional[str] = None) -> str:
    prompt_path = resolve_prompt_template_path(path)
    with open(prompt_path, "r", encoding="utf-8") as f:
        return f.read()


def build_llm() -> ChatOpenAI:
    llm_kwargs = {
        "model": settings.openai_model,
        "temperature": settings.openai_temperature,
        "api_key": settings.openai_api_key,
    }

    if settings.openai_base_url:
        llm_kwargs["base_url"] = settings.openai_base_url

    return ChatOpenAI(**llm_kwargs)


def build_prompt_vars(request: ContentGenerateRequest) -> dict:
    """组装 Prompt 变量（渲染与实际调用共用，保证两者逐字同源）。"""
    return {
        "count": request.count,
        "topic": request.topic,
        "reason": request.reason,
        "audience": request.audience,
        "tone": request.tone,
        "audience_insights": (request.audience_insights or "").strip()
        or "（无写作素材包，请仅依据选题与受众正常创作，勿编造评论反馈）",
        "task_context": (request.task_context or "").strip()
        or "（无已确认创作任务；请依据选题与受众创作，勿编造用户意图）",
        "format_instructions": PydanticOutputParser(
            pydantic_object=ContentGenerateResponse
        ).get_format_instructions(),
    }


def render_prompt(request: ContentGenerateRequest) -> str:
    """返回本次 LLM 调用实际使用的完整 Prompt 文本。

    与 generate_contents 内部渲染**同一份逻辑**，保证落盘证据与实际发送内容同源。
    """
    template = load_prompt_template(getattr(request, "prompt_template_path", None))
    prompt = ChatPromptTemplate.from_template(template)
    # 与链路的 invoke 走同一条渲染路径：取实际发送给模型的消息内容（不含 "Human: " 角色前缀）
    return "\n".join(
        str(m.content) for m in prompt.format_prompt(**build_prompt_vars(request)).to_messages()
    )


def generate_contents(request: ContentGenerateRequest) -> ContentGenerateResponse:
    template = load_prompt_template(getattr(request, "prompt_template_path", None))

    parser = PydanticOutputParser(pydantic_object=ContentGenerateResponse)

    prompt = ChatPromptTemplate.from_template(template)
    llm = build_llm()

    chain = prompt | llm | parser

    result = chain.invoke(build_prompt_vars(request))

    return result


def generate_contents_with_template(
    request: ContentGenerateRequest, template_text: str
) -> ContentGenerateResponse:
    """用**给定模板文本**生成正文（离线 A/B 验证用）。

    与 `generate_contents` 的唯一区别是模板来源：这里直接传入模板文本，
    不走路径解析，从而可以对比 app/prompts/ 之外的基线模板，
    而不必把基线文件放进生产 Prompt 目录（那会破坏「唯一正文 Prompt」契约）。
    """
    parser = PydanticOutputParser(pydantic_object=ContentGenerateResponse)
    prompt = ChatPromptTemplate.from_template(template_text)
    llm = build_llm()
    chain = prompt | llm | parser
    return chain.invoke(build_prompt_vars(request))
