"""意图分析：Schema 与检索门禁（不依赖 LLM；不接入生产爬虫）。"""

from pathlib import Path

from pydantic import ValidationError

from app.models.schemas import ResearchBrief
from app.services.intent_analyzer import (
    RetrievalGateError,
    brief_allows_retrieval,
    run_with_retrieval_gate,
)


def test_clarify_requires_question_and_forbids_exclude():
    try:
        ResearchBrief(status="needs_clarification", clarifying_question="")
        raise AssertionError("expected ValidationError")
    except ValidationError:
        pass

    try:
        ResearchBrief(
            status="needs_clarification",
            clarifying_question="你指哪一个萨宁？",
            exclude_terms=["电竞"],
        )
        raise AssertionError("expected ValidationError")
    except ValidationError:
        pass

    ok = ResearchBrief(
        status="needs_clarification",
        clarifying_question="你指的是小说《萨宁》吗？",
    )
    assert ok.status == "needs_clarification"
    assert ok.assistant_reply == "你指的是小说《萨宁》吗？"  # 从 clarifying 回填
    assert not brief_allows_retrieval(ok)

    # 只写口语回复也可过门禁字段
    from_reply = ResearchBrief(
        status="needs_clarification",
        assistant_reply="是小说那本，还是电竞那位？",
    )
    assert from_reply.clarifying_question == "是小说那本，还是电竞那位？"
    assert not brief_allows_retrieval(from_reply)


def test_ready_requires_goal_and_keywords():
    try:
        ResearchBrief(
            status="ready",
            subject="小说《萨宁》",
            task_goal="",
            search_keywords=["萨宁 小说"],
        )
        raise AssertionError("expected ValidationError")
    except ValidationError:
        pass
    try:
        ResearchBrief(
            status="ready",
            subject="小说《萨宁》",
            task_goal="读者评价",
            search_keywords=[],
        )
        raise AssertionError("expected ValidationError")
    except ValidationError:
        pass


def test_gate_blocks_clarify_and_invalid():
    called = {"n": 0}

    def retrieve():
        called["n"] += 1
        return "HIT"

    brief = ResearchBrief(
        status="needs_clarification",
        clarifying_question="请说明《萨宁》指什么？",
    )
    try:
        run_with_retrieval_gate(brief, retrieve)
        raise AssertionError("expected RetrievalGateError")
    except RetrievalGateError:
        pass
    assert called["n"] == 0

    try:
        run_with_retrieval_gate(None, retrieve, parse_error=RuntimeError("parse fail"))
        raise AssertionError("expected RetrievalGateError")
    except RetrievalGateError:
        pass
    assert called["n"] == 0


def test_gate_allows_ready():
    called = {"n": 0}

    def retrieve():
        called["n"] += 1
        return "HIT"

    brief = ResearchBrief(
        status="ready",
        subject="小说《萨宁》",
        domain="文学阅读",
        task_goal="搜集读者评价",
        search_keywords=["萨宁 读后感", "萨宁 小说"],
    )
    assert (brief.assistant_reply or "").strip()  # ready 漏填时校验器兜底
    assert run_with_retrieval_gate(brief, retrieve) == "HIT"
    assert called["n"] == 1


def test_intent_prompt_introduces_full_creation_loop():
    text = Path("app/prompts/intent_analysis_prompt.txt").read_text(encoding="utf-8")
    assert "创作帮手" in text
    assert "你能做什么" in text
    assert "不要自称「意图分析」" in text
    assert "不要把产品说成「选题简报/搜什么词」" in text
    assert "你是博主身边的选题助手「意图分析」" not in text


if __name__ == "__main__":
    test_clarify_requires_question_and_forbids_exclude()
    test_ready_requires_goal_and_keywords()
    test_gate_blocks_clarify_and_invalid()
    test_gate_allows_ready()
    print("all unit tests passed")
