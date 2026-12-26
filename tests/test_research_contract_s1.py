"""
Stage 6 A6-9 / S1：选题研究数据契约测试。

覆盖范围（严格限定在 S1 交付内容）：
  1. ResearchBrief.material_mode —— 可选性 + 向后兼容
  2. search_keywords 按 material_mode 的条件校验（四种情形）
  3. ResearchFinding 五要素 + 计数契约字段
  4. ResearchScope 能力边界常量（evidence_attribution_verified 等）
  5. ResearchTopicsResult / session 存储字段（research_topics）
  6. AgentRunRequest.handoff_id + MaterialSource="handoff"

不覆盖（属 S2/S3/S4）：
  - 适配层转换、摘录回溯、综合器、API、前端
"""
import pytest
from pydantic import ValidationError

from app.models.schemas import (
    AgentRunRequest,
    ResearchBrief,
    ResearchEvidenceRef,
    ResearchFinding,
    ResearchScope,
    ResearchSessionRecord,
    ResearchTopicsResult,
)


def _brief(**kw):
    """构造一个 ready Brief 的最小合法基线。"""
    base = dict(
        status="ready",
        assistant_reply="好，我先看看。",
        subject="测试题材",
        task_goal="研究这个方向的讨论情况",
    )
    base.update(kw)
    return ResearchBrief(**base)


# ── 1. material_mode：可选 + 向后兼容 ──────────────────────────────────


def test_material_mode_defaults_to_none():
    """未提供 material_mode 时为 None（旧调用行为不变）。"""
    b = _brief(search_keywords=["真实主题"])
    assert b.material_mode is None


def test_legacy_brief_without_material_mode_still_validates():
    """旧调用：不带 material_mode 且带 keywords → 校验通过。"""
    b = _brief(search_keywords=["真实主题"])
    assert b.search_keywords == ["真实主题"]


def test_material_mode_accepts_all_three_values():
    for mode in ("reuse", "new_crawl", "reuse_then_supplement"):
        b = _brief(material_mode=mode, search_keywords=["真实主题"])
        assert b.material_mode == mode


def test_material_mode_rejects_unknown_value():
    with pytest.raises(ValidationError):
        _brief(material_mode="whatever", search_keywords=["真实主题"])


# ── 2. search_keywords 条件校验（四种情形）───────────────────────────


def test_reuse_allows_empty_search_keywords():
    """reuse = 不检索，不应有检索词。"""
    b = _brief(material_mode="reuse", search_keywords=[])
    assert b.search_keywords == []


def test_new_crawl_requires_search_keywords():
    """new_crawl = 新检索，关键词必须非空。"""
    with pytest.raises(ValidationError) as ei:
        _brief(material_mode="new_crawl", search_keywords=[])
    assert "search_keywords" in str(ei.value)


def test_reuse_then_supplement_allows_empty_search_keywords_initially():
    """reuse_then_supplement 初始阶段可留空（补采时另行校验）。"""
    b = _brief(material_mode="reuse_then_supplement", search_keywords=[])
    assert b.search_keywords == []


def test_missing_material_mode_keeps_original_keyword_rule():
    """未提供 material_mode → 保持原规则（缺关键词仍失败）。"""
    with pytest.raises(ValidationError) as ei:
        _brief(search_keywords=[])
    assert "search_keywords" in str(ei.value)


def test_keywords_are_stripped_and_empties_dropped():
    b = _brief(material_mode="new_crawl", search_keywords=["  真实主题  ", "", "   "])
    assert b.search_keywords == ["真实主题"]


def test_needs_clarification_unaffected_by_material_mode():
    """needs_clarification 分支不受 material_mode 影响。"""
    b = ResearchBrief(
        status="needs_clarification",
        assistant_reply="你想看哪个方向？",
        material_mode="reuse",
        search_keywords=[],
    )
    assert b.clarifying_question


# ── 3. ResearchFinding 五要素 + 计数契约 ──────────────────────────────


def test_research_finding_carries_five_elements():
    """五要素：发现什么/为什么/什么证据/什么局限/下一步。"""
    f = ResearchFinding(
        finding_id="f1",
        title="入坑路径",
        finding="用户常问从哪首作品开始接触某制作人",
        why="多条笔记的评论区反复出现入门询问",
        evidence=[ResearchEvidenceRef(note_id="n1", kind="comment", excerpt="原话")],
        note_count=4,
        evidence_count=8,
        comment_evidence_count=8,
        confidence_phrase="证据相对充分",
        limitations="仅基于本次采集样本",
        next_actions=["可基于此方向进入创作"],
    )
    assert f.finding
    assert f.why
    assert f.evidence
    assert f.limitations
    assert f.next_actions
    assert f.confidence_phrase


def test_research_finding_defaults_are_empty_not_fabricated():
    """默认不得预填计数或结论（计数由后端算）。"""
    f = ResearchFinding()
    assert f.note_count == 0
    assert f.evidence_count == 0
    assert f.comment_evidence_count == 0
    assert f.confidence_phrase == ""
    assert f.evidence == []


def test_research_evidence_ref_verified_semantics_is_excerpt_only():
    """verified=True 只表示摘录命中，不代表采集期归属验证。"""
    e = ResearchEvidenceRef(note_id="n1", kind="comment", excerpt="原话", verified=True)
    assert e.verified is True
    assert e.source == "research_bundle"
    assert e.comment_id is None


# ── 4. ResearchScope 能力边界常量 ─────────────────────────────────────


def test_scope_discloses_evidence_capability_boundaries():
    """能力边界必须如实披露，不得隐去。"""
    s = ResearchScope()
    assert s.evidence_attribution_verified is False
    assert s.evidence_id_dedup_available is False
    assert s.comment_id_available is False


def test_scope_records_sampling_method():
    s = ResearchScope()
    assert s.sampling == "engagement_order"


# ── 5. ResearchTopicsResult + session 存储 ─────────────────────────────


def test_research_topics_result_carries_result_and_scope():
    f = ResearchFinding(finding_id="f1", title="t", finding="发现")
    r = ResearchTopicsResult(
        summary="调查完成",
        findings=[f],
        scope=ResearchScope(notes_used=3),
        limitations=["采样按互动量排序，可能偏向热门笔记"],
        note_ids_used=["n1", "n2"],
    )
    assert r.findings[0].finding_id == "f1"
    assert r.scope.notes_used == 3
    assert r.limitations
    assert r.note_ids_used == ["n1", "n2"]


def test_research_topics_result_has_created_at_for_claims_coverage():
    """created_at 必须存在：claims coverage 判定须显式传合法时间，
    否则会因历史数据豁免逻辑静默退化为 not_attempted。"""
    r = ResearchTopicsResult(created_at="2026-11-25T00:00:00")
    assert r.created_at == "2026-11-25T00:00:00"


def test_old_session_without_research_topics_loads():
    """旧会话缺 research_topics → None，向后兼容。"""
    rec = ResearchSessionRecord(research_session_id="s1")
    assert rec.research_topics is None


def test_session_can_carry_research_topics():
    r = ResearchTopicsResult(summary="调查完成")
    rec = ResearchSessionRecord(research_session_id="s2", research_topics=r)
    assert rec.research_topics is not None
    assert rec.research_topics.summary == "调查完成"


# ── 6. handoff 契约 ────────────────────────────────────────────────────


def test_agent_run_request_accepts_handoff_id():
    ar = AgentRunRequest(handoff_id="h1")
    assert ar.handoff_id == "h1"


def test_agent_run_request_material_source_defaults_to_none():
    """旧客户端不传 material_source → None，保持旧语义。"""
    assert AgentRunRequest().material_source is None


def test_agent_run_request_accepts_handoff_material_source():
    ar = AgentRunRequest(material_source="handoff", handoff_id="h1")
    assert ar.material_source == "handoff"
