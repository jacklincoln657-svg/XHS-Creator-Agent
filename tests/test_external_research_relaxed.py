# -*- coding: utf-8 -*-
"""外部资料证据口径单元测试（**单一规则**，无 strict/relaxed 双模式）。

覆盖：
  · supported 门槛：搜索摘要 + 可读摘录 + 来源落地 → 可成立（与抓取正文同等）
  · 来源落地校验：摘录必须能在 Collector 记录的该 URL 摘要里匹配上
  · 冲突优先：显式 conflicts / 冲突型 open_questions 不得留在 supported
  · 三态分级：supported→可直接陈述，partial→线索性参考，
    conflicting/contradicted/unverified→冲突或不可用
  · 材料块：三段式；线索性参考保留结论摘要与原文摘录但不得出现「可作事实依据」
"""

from __future__ import annotations

from app.models.external_facts import (
    ExternalFactItem,
    ExternalSource,
    FACT_STATUS_CONFLICTING,
    FACT_STATUS_PARTIAL,
    FACT_STATUS_SUPPORTED,
    FACT_STATUS_UNVERIFIED,
)
from app.services.external_research_service import (
    EvidenceCollector,
    _split_submission,
)
from app.services.material_blocks import build_external_reference_block

_SNIPPET_TEXT = "鹿乃于2015年5月20日以《Stella-rium》作为主流出道单曲出道。" * 2


def _snippet_collector() -> EvidenceCollector:
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "search_snippet",
            "title": "鹿乃 - Wikipedia",
            "url": "https://ja.wikipedia.org/wiki/%E9%B9%BF%E4%B9%83",
            "snippet": _SNIPPET_TEXT,
        }
    )
    return c


# ── 1. supported 门槛（单一规则）─────────────────────────────────────
def test_search_snippet_can_support_supported():
    """搜索摘要 + 可读摘录 + 来源落地 → 可保持 supported。"""
    c = _snippet_collector()
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "鹿乃于 2015 年以《Stella-rium》主流出道。",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "鹿乃 - Wikipedia",
                            "url": "https://ja.wikipedia.org/wiki/%E9%B9%BF%E4%B9%83",
                            "relevant_excerpt": _SNIPPET_TEXT,
                            "kind": "search_snippet",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].support_status == FACT_STATUS_SUPPORTED
    assert findings[0].sources[0].kind == "search_snippet"
    assert findings[0].sources[0].relevant_excerpt


def test_rejects_excerpt_not_in_collector():
    """摘录必须在 Collector 记录的该 URL 摘要里匹配上，否则不可用。"""
    c = _snippet_collector()
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "x",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://ja.wikipedia.org/wiki/%E9%B9%BF%E4%B9%83",
                            "relevant_excerpt": "这是一段从未出现在任何检索结果里的伪造内容。" * 3,
                            "kind": "search_snippet",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED
    assert findings[0].sources[0].relevant_excerpt == ""


def test_rejects_url_never_retrieved():
    """URL 未被检索过 → 摘录清空，不得支撑 supported。"""
    c = _snippet_collector()
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "x",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://example.com/never-searched",
                            "relevant_excerpt": _SNIPPET_TEXT,
                            "kind": "search_snippet",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED
    assert findings[0].sources[0].relevant_excerpt == ""


def test_without_collector_keeps_no_evidence_behavior():
    """无 Collector 时（拿不到落地校验依据）不得把摘录当成可支撑证据。"""
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "x",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://example.com/x",
                            "relevant_excerpt": _SNIPPET_TEXT,
                            "kind": "search_snippet",
                        }
                    ],
                }
            ],
        },
    )
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED


# ── 2. 冲突优先 ────────────────────────────────────────────────────────
def test_supported_with_conflicts_downgraded_to_conflicting():
    """显式记录 conflicts 时，即使有摘录也不得留在 supported。"""
    c = _snippet_collector()
    items, _findings, _ = _split_submission(
        {
            "items": [
                {
                    "claim_id": "c1",
                    "claim": "鹿乃出道年份",
                    "status": "supported",
                    "conclusion": "2015",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://ja.wikipedia.org/wiki/%E9%B9%BF%E4%B9%83",
                            "relevant_excerpt": _SNIPPET_TEXT,
                            "kind": "search_snippet",
                        }
                    ],
                    "conflicts": ["来源A称2015年，来源B称2016年"],
                }
            ],
            "content_findings": [],
        },
        collector=c,
    )
    assert items[0].status == FACT_STATUS_CONFLICTING


def test_supported_with_conflict_open_question_downgraded():
    """open_questions 里明确写了冲突 → 不得留在 supported。"""
    c = _snippet_collector()
    _items, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "x",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://ja.wikipedia.org/wiki/%E9%B9%BF%E4%B9%83",
                            "relevant_excerpt": _SNIPPET_TEXT,
                            "kind": "search_snippet",
                        }
                    ],
                    "open_questions": ["来源之间存在冲突：出道年份不一致"],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].support_status == FACT_STATUS_CONFLICTING


# ── 3. 三态分级 ───────────────────────────────────────────────────────
def _item(status: str, **kw) -> ExternalFactItem:
    return ExternalFactItem(
        claim_id="c1",
        claim="鹿乃的代表作清单",
        status=status,
        conclusion="已找到部分来源，涉及《Stella-rium》与《春に落ちて》。",
        sources=[
            ExternalSource(
                title="鹿乃 - Wikipedia",
                url="https://ja.wikipedia.org/wiki/%E9%B9%BF%E4%B9%83",
                source_type="authority",
                relevant_excerpt=_SNIPPET_TEXT,
                kind="search_snippet",
            )
        ],
        scope="",
        limitations=["未逐条核验"],
        conflicts=[],
        **kw,
    )


def test_three_state_sections_present():
    """三段式：可直接陈述 / 线索性参考 / 冲突或不可用。"""
    block = build_external_reference_block(
        [
            _item(FACT_STATUS_SUPPORTED),
            _item(FACT_STATUS_PARTIAL),
            _item(FACT_STATUS_CONFLICTING),
        ]
    )
    assert "【可直接陈述】" in block
    assert "【线索性参考】" in block
    assert "【冲突或不可用】" in block


def test_partial_goes_to_leads_section_with_content():
    """partial → 线索性参考：保留结论摘要与原文摘录，但不得出现强标签。"""
    block = build_external_reference_block([_item(FACT_STATUS_PARTIAL)])
    assert "可用结论：无" not in block
    assert "结论摘要" in block
    assert "Stella-rium" in block
    assert "原文：" in block
    assert "可作事实依据" not in block
    assert "线索性参考" in block


def test_conflicting_goes_to_conflict_section():
    """conflicting → 冲突或不可用：保留来源，不得择一。"""
    block = build_external_reference_block([_item(FACT_STATUS_CONFLICTING)])
    assert "可作事实依据" not in block
    assert "冲突或不可用" in block
    assert "不得择一" in block or "不得擅自选一边" in block


def test_supported_keeps_strong_tag():
    """supported → 可直接陈述：保留状态标签、来源与原文摘录。"""
    block = build_external_reference_block([_item(FACT_STATUS_SUPPORTED)])
    assert "【可直接陈述】" in block
    assert "[supported]" in block
    assert "原文：" in block
    # 可直接陈述段不应出现线索性参考/冲突标签
    assert "线索性参考｜" not in block
    assert "冲突或不可用｜" not in block


def test_unverified_goes_to_conflict_section():
    """unverified → 冲突或不可用段（不可用）。"""
    block = build_external_reference_block([_item(FACT_STATUS_UNVERIFIED)])
    assert "可作事实依据" not in block
    assert "冲突或不可用" in block
