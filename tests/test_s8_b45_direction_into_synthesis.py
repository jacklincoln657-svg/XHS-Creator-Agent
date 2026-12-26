"""S8 批次 4.5 · P1「方向进综合」—— 第二轮 Findings 必须受用户已确认方向约束。

⚠️ 背景（缺口）：
    用户在第一轮敲定的方向，此前只影响「**采集什么**」（定向采集检索词），
    **不影响**「**结论怎么写**」—— `synthesize_findings` 没有任何方向参数。
    ⇒ 第二轮 Findings 可能与用户敲定的方向无关。

⚠️ 本轮范围：**最小改动** —— 把方向作为 Prompt 约束传入，**不加**新状态体系。
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.research_synthesis import (  # noqa: E402
    build_direction_block,
    synthesize_findings,
)


# ── ① build_direction_block ──────────────────────────────────────────

def test_direction_block_empty_when_no_direction():
    """无方向 ⇒ 空串 ⇒ 综合行为与改造前**完全一致**。"""
    assert build_direction_block("") == ""
    assert build_direction_block(None) == ""
    assert build_direction_block("   ") == ""


def test_direction_block_contains_direction_and_guard():
    """有方向 ⇒ 必须含方向文本 + 「不得编造」纪律。"""
    block = build_direction_block("暗黑童话氛围向的冷门解谜")
    assert "暗黑童话氛围向的冷门解谜" in block
    assert "不得据此编造" in block or "不得编造" in block
    assert "以材料为准" in block


def test_direction_block_mentions_filter_semantics():
    """方向块必须说明「筛选/收窄」语义（不是「只输出这个」）。"""
    block = build_direction_block("某方向")
    assert "筛选" in block or "收窄" in block


# ── ② synthesize_findings 接受 direction 参数 ────────────────────────

def test_synthesize_findings_accepts_direction_kwarg():
    """新参数必须是**可选**（缺省 = 不传方向 ⇒ 行为不变）。"""
    import inspect

    sig = inspect.signature(synthesize_findings)
    assert "direction" in sig.parameters
    assert sig.parameters["direction"].default == ""


def test_synthesize_findings_without_direction_unchanged():
    """不传 direction ⇒ 走老路径（无 LLM 时返回空 + 标注降级）。"""
    findings, obs, _summary = synthesize_findings(
        works=[],
        singles=[],
        allowed_note_ids=set(),
        created_at="2026-12-01T00:00:00+00:00",
        llm=None,
    )
    assert findings == []
    assert obs["parse_error"] == "no_llm_provided"


# ── ③ Prompt 模板包含方向槽位 ───────────────────────────────────────

def _prompt_template():
    from langchain_core.prompts import ChatPromptTemplate

    return ChatPromptTemplate.from_template(
        (ROOT / "app/prompts/research_topic_synthesis_prompt.txt").read_text(
            encoding="utf-8"
        )
    )


def test_prompt_template_has_direction_slot():
    tpl = _prompt_template()
    assert "research_direction_block" in tpl.input_variables


def test_prompt_renders_direction_block():
    tpl = _prompt_template()
    out = tpl.invoke(
        {
            "materials_block": "### note_id=n1\ntitle=t",
            "format_instructions": "{JSON}",
            "research_direction_block": build_direction_block("测试方向XYZ"),
        }
    ).to_string()
    assert "测试方向XYZ" in out
    assert "本轮已确认的研究方向" in out


def test_prompt_without_direction_has_no_direction_text():
    """无方向 ⇒ 渲染结果里**不得**出现方向块标题（完全不变）。"""
    tpl = _prompt_template()
    out = tpl.invoke(
        {
            "materials_block": "M",
            "format_instructions": "F",
            "research_direction_block": build_direction_block(""),
        }
    ).to_string()
    assert "本轮已确认的研究方向" not in out


def test_prompt_keeps_json_example_escaping():
    """方向槽位不得破坏 JSON 示例的 `{{`/`}}` 转义。"""
    tpl = _prompt_template()
    out = tpl.invoke(
        {
            "materials_block": "M",
            "format_instructions": "F",
            "research_direction_block": build_direction_block("D"),
        }
    ).to_string()
    assert "{{" not in out
    assert "}}" not in out
    assert '"findings"' in out
    assert '"supporting_evidence"' in out


# ── ④ 调用点传方向 ───────────────────────────────────────────────────

def test_service_passes_direction_to_synthesis():
    """`research_topics_service` 必须把方向传给综合器。"""
    src = (ROOT / "app/services/research/research_topics_service.py").read_text(
        encoding="utf-8"
    )
    assert "direction=_direction" in src
    assert "creation_commit.direction_of(session)" in src


def test_direction_source_is_creation_commit():
    """方向来源必须是 `direction_of`（与写稿判据同源，不引第二套口径）。"""
    src = (ROOT / "app/services/research/research_topics_service.py").read_text(
        encoding="utf-8"
    )
    assert "_direction = creation_commit.direction_of(session)" in src
