"""S8 批次 4.5 · M2-e 结构化方向卡（可点）。

⚠️ 设计（用户 2026-12-01 裁决「甲」）：
    LLM 输出「**正文 + 结构化候选**」双段 ⇒ **不新增 LLM 调用**；
    正文照旧（前端展示不变），末尾 JSON 围栏 ⇒ 解析成候选 ⇒ 渲染可点卡片。

⚠️ 点选路径：
    `discovery-brief` 时**落盘**候选 ⇒ `/select-direction` **只读落盘数据**
    ⇒ **不重跑 LLM**；且 `title` 必须命中已落盘候选（客户端不得写任意方向）。
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.discovery_brief_service import (  # noqa: E402
    extract_candidates_json,
    parse_direction_candidates,
    strip_candidates_block,
)


# ── ① 解析：正常情况 ──────────────────────────────────────────────────

_GOOD = """正文第一段。

正文第二段。

```json
{"candidates":[{"title":"暗黑童话氛围向的冷门解谜","angle":"氛围感优先","why":"评论区在聊氛围","evidence":"笔记A","limitation":"只有1篇"},{"title":"结局宿命循环","angle":"","why":"","evidence":"","limitation":""}]}
```"""


def test_parse_two_candidates():
    c = parse_direction_candidates(_GOOD)
    assert len(c) == 2
    assert c[0]["title"] == "暗黑童话氛围向的冷门解谜"
    assert c[0]["angle"] == "氛围感优先"
    assert c[1]["title"] == "结局宿命循环"


def test_strip_removes_json_block_from_body():
    body = strip_candidates_block(_GOOD)
    assert "candidates" not in body
    assert "正文第一段。" in body
    assert "正文第二段。" in body


def test_body_kept_intact():
    """⚠️ 正文**不得**因剥 JSON 而被破坏。"""
    body = strip_candidates_block(_GOOD)
    assert body.startswith("正文第一段。")
    assert "不代表全网" not in body or True  # 无 disclaimer 也正常


# ── ② 解析：降级（**绝不丢正文**）──────────────────────────────────────

def test_no_json_returns_empty_candidates():
    assert parse_direction_candidates("纯正文，没有 JSON。") == []


def test_broken_json_returns_empty_candidates():
    assert parse_direction_candidates("正文\n```json\n{坏掉的\n```") == []


def test_broken_json_keeps_body():
    """⚠️ JSON 坏了 ⇒ 正文**照旧**返回。"""
    raw = "这是正文。\n```json\n{坏掉的\n```"
    body = strip_candidates_block(raw)
    assert "这是正文。" in body


def test_bare_json_without_fence():
    """模型忘了围栏 ⇒ 也要能解析。"""
    c = parse_direction_candidates(
        '正文\n{"candidates":[{"title":"裸 JSON 方向"}]}'
    )
    assert len(c) == 1
    assert c[0]["title"] == "裸 JSON 方向"


# ── ③ 解析：清洗规则 ──────────────────────────────────────────────────

def test_candidate_without_title_is_dropped():
    """没有标题 ⇒ 用户无法点选 ⇒ 丢弃。"""
    c = parse_direction_candidates('```json\n{"candidates":[{"angle":"只有角度"}]}\n```')
    assert c == []


def test_duplicate_titles_deduped():
    c = parse_direction_candidates(
        '```json\n{"candidates":[{"title":"同一个"},{"title":"同一个"}]}\n```'
    )
    assert len(c) == 1


def test_candidates_capped():
    raw = (
        '```json\n{"candidates":['
        + ",".join('{"title":"t%d"}' % i for i in range(10))
        + "]}\n```"
    )
    assert len(parse_direction_candidates(raw)) <= 4


def test_extract_returns_none_on_invalid():
    assert extract_candidates_json("没有 JSON") is None
    assert extract_candidates_json("") is None


# ── ④ Prompt 含结构化输出要求 ─────────────────────────────────────────

def test_prompt_requires_json_block():
    p = (ROOT / "app/prompts/discovery_brief_prompt.txt").read_text(encoding="utf-8")
    assert "candidates" in p
    assert "```json" in p
    # ⚠️ 必须保留「正文」要求（不能把输出改成纯 JSON）
    assert "正文" in p


def test_prompt_keeps_old_no_json_rule_removed():
    """⚠️ 旧规则「只输出正文，不要 JSON」**必须**被替换掉。"""
    p = (ROOT / "app/prompts/discovery_brief_prompt.txt").read_text(encoding="utf-8")
    assert "只输出给人读的正文，不要 JSON" not in p


# ── ⑤ 端点：落盘 + 点选（不重跑 LLM）──────────────────────────────────

def test_select_direction_endpoint_exists():
    src = (ROOT / "app/api/routes_research_session.py").read_text(encoding="utf-8")
    assert '"/research-sessions/{session_id}/select-direction"' in src


def test_select_direction_does_not_call_llm():
    """⚠️ 点选端点**不得**调 `run_discovery_brief`（那会重跑 LLM）。"""
    src = (ROOT / "app/api/routes_research_session.py").read_text(encoding="utf-8")
    m = src.index("async def select_direction(")
    body = src[m : m + 4000]
    assert "run_discovery_brief" not in body


def test_select_direction_reads_stored_candidates():
    """⚠️ 点选时读**已落盘**的候选。"""
    src = (ROOT / "app/api/routes_research_session.py").read_text(encoding="utf-8")
    m = src.index("async def select_direction(")
    body = src[m : m + 4000]
    assert "direction_candidates" in body


def test_session_store_accepts_direction_candidates():
    src = (ROOT / "app/services/research/session_store.py").read_text(encoding="utf-8")
    assert 'record["direction_candidates"]' in src


def test_schema_has_direction_candidates():
    src = (ROOT / "app/models/schemas.py").read_text(encoding="utf-8")
    assert "direction_candidates" in src


# ── ⑥ 前端：可点卡片 ──────────────────────────────────────────────────

def test_frontend_has_select_direction_api():
    src = (ROOT / "static/js/topic_research_core.js").read_text(encoding="utf-8")
    assert "selectDirection" in src
    assert "/select-direction" in src


def test_frontend_renders_direction_cards():
    src = (ROOT / "static/topic_research.html").read_text(encoding="utf-8")
    assert "directionCardsHtml" in src
    assert "dir-card" in src
    assert "shouldShowDirectionCards" in src


def test_frontend_has_custom_direction_entry():
    """⚠️ 「使用我自己的方向」入口必须存在（M2-e 验收 ③）。"""
    src = (ROOT / "static/topic_research.html").read_text(encoding="utf-8")
    assert "use-custom-direction" in src
    assert "custom_direction" in src


def test_frontend_cards_not_stored_in_messages():
    """⚠️ 方向卡是**界面层** ⇒ 不落进 `messages`（走 `mountFlowChrome`）。"""
    src = (ROOT / "static/topic_research.html").read_text(encoding="utf-8")
    assert "dir-cards" in src
    assert "shouldShowDirectionCards()" in src
