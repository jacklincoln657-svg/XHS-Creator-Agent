import json
from pathlib import Path

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser
from langchain_openai import ChatOpenAI

from app.core.config import settings
from app.models.schemas import (
    TopicGenerateRequest,
    TopicGenerateResponse,
    TopicItem,
)


def load_prompt_template() -> str:
    prompt_path = Path("app/prompts/topic_generation_prompt.txt")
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


def generate_topics(request: TopicGenerateRequest) -> TopicGenerateResponse:
    template = load_prompt_template()

    prompt = ChatPromptTemplate.from_template(template)
    llm = build_llm()
    parser = StrOutputParser()

    chain = prompt | llm | parser

    allow_f = bool(getattr(request, "allow_fictional_experience", True))
    fictional_auth = (
        f"allow_fictional_experience={'是' if allow_f else '否'}。"
        + (
            "标题可用亲历式钩子（不强制）；禁止把样本作者身份伪装成当前创作者真实履历。"
            if allow_f
            else (
                "禁止无真实经历依据的「我亲测/我踩坑/我做成了」类标题；"
                "改为现象/指南/避雷/盘点视角，保留痛点与做法信息。"
            )
        )
    )

    result_text = chain.invoke(
        {
            "count": request.count,
            "audience": request.audience,
            "summary": request.summary,
            "top_keywords": ", ".join(request.top_keywords),
            "top_tags": ", ".join(request.top_tags),
            "title_patterns": ", ".join(request.title_patterns),
            "insight_points": "\n".join(f"- {point}" for point in request.insight_points),
            "audience_insights": (request.audience_insights or "").strip() or "（无写作素材包，请仅依据上方分析生成）",
            "task_context": (request.task_context or "").strip()
            or "（无已确认创作任务；请依据受众与分析结果生成，勿编造用户意图）",
            "allow_fictional_experience": fictional_auth,
        }
    )

    try:
        parsed = json.loads(result_text)
        topics_data = parsed.get("topics", [])
        topics = [TopicItem(**item) for item in topics_data]
        return TopicGenerateResponse(topics=topics)
    except Exception as e:
        raise ValueError(f"Failed to parse LLM output as JSON: {e}\nRaw output:\n{result_text}")