"""选题 Prompt 变量必须与 generate_topics 传入键一致（防服务端起不来后的运行时炸）。"""

from pathlib import Path

from langchain_core.prompts import ChatPromptTemplate

from app.models.schemas import TopicGenerateRequest
from app.services.topic_service import load_prompt_template


def test_topic_prompt_vars_covered_by_invoke_keys():
    template = load_prompt_template()
    prompt = ChatPromptTemplate.from_template(template)
    required = set(prompt.input_variables)
    # 与 topic_service.generate_topics 的 invoke dict 对齐
    provided = {
        "count",
        "audience",
        "summary",
        "top_keywords",
        "top_tags",
        "title_patterns",
        "insight_points",
        "audience_insights",
        "task_context",
        # Module 2：虚构授权闸门（选题标题不得使用无依据的第一人称亲历）
        "allow_fictional_experience",
    }
    missing = required - provided
    assert not missing, f"topic prompt missing invoke keys: {missing}"


def test_topic_request_defaults_allow_empty_insights():
    req = TopicGenerateRequest(
        summary="s",
        top_keywords=[],
        top_tags=[],
        title_patterns=[],
        insight_points=[],
    )
    assert req.audience_insights == ""
    assert req.task_context == ""
    assert Path("app/prompts/topic_generation_prompt.txt").exists()
