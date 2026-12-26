# -*- coding: utf-8 -*-
"""证据范围（evidence_scope）：只描述事实，不判定充分性。

关键不变式（钉住这些，防止后续被当成筛选器/评分器使用）：
1. 不输出「证据充分 / 证据不足」这类结论
2. 不可判定的维度显式写「未知」，不写 0、不写估算值
3. 来源篇数不被表述成独立证据数
4. `is_core_claim` 的真实含义被标注清楚
5. 不改变任何既有产出（Writer / Topic / Opportunity）
"""

from __future__ import annotations

from pathlib import Path

from app.models.schemas import BodyClaim, BodyEvidence, NoteBodyAnalysis
from app.services.evidence_scope import (
    UNKNOWN,
    build_evidence_scope,
    format_evidence_scope,
)
from app.services.writing_ammo import NoteAmmo, WritingAmmoPack

# ── 判定词黑名单：出现即视为越界（职责边界被破坏）─────────────────────
_FORBIDDEN_VERDICT_WORDS = (
    "证据充分",
    "证据不足",
    "证据不够",
    "证据足够",
    "较为充分",
    "不够充分",
    "充分性高",
    "可以推断",
    "足以支撑",
)

# 固定免责声明本身含有「证据充分」字样，属于**否定用法**，不是判断。
# 扫描前先剔除，避免把免责声明误判为越界。
_DISCLAIMER_PHRASES = (
    "不得当作「证据充分」的结论",
    "不代表这些论点支持当前创作论点",
    "本统计只描述证据覆盖面，不判定证据是否充分",
)


def _strip_disclaimers(text: str) -> str:
    for phrase in _DISCLAIMER_PHRASES:
        text = text.replace(phrase, "")
    return text


def _claim(text: str, *, core: bool = False) -> BodyClaim:
    return BodyClaim(
        claim_type="content",
        text=text,
        evidence=[
            BodyEvidence(
                excerpt=text[:20],
                verified=True,
            )
        ],
        is_core_claim=core,
    )


def _ammo(
    note_id: str,
    *,
    claims: list | None = None,
    signals: list | None = None,
    disputes: list | None = None,
) -> NoteAmmo:
    ammo = NoteAmmo(note_id=note_id, title=f"标题{note_id}", source_label=note_id)
    if claims is not None:
        ammo.body_analysis = NoteBodyAnalysis(
            note_id=note_id,
            title=f"标题{note_id}",
            claims=claims,
        )
    if signals:
        ammo.audience_signals = list(signals)
    if disputes:
        ammo.disputes = list(disputes)
    return ammo


def _pack(notes: list, *, degraded: list | None = None) -> WritingAmmoPack:
    pack = WritingAmmoPack()
    pack.notes = list(notes)
    pack.degraded = list(degraded or [])
    return pack


# ── 职责边界 ──────────────────────────────────────────────────────────
def test_scope_contains_no_sufficiency_verdict():
    scope = build_evidence_scope(
        _pack([_ammo("n1", claims=[_claim("内容一")], signals=["信号一"])]),
        goal="写一篇分享",
        topic="话题",
        angle="角度",
    )
    text = format_evidence_scope(scope)
    scanned = _strip_disclaimers(text)
    for word in _FORBIDDEN_VERDICT_WORDS:
        assert word not in scanned, f"证据范围块出现了充分性判断词：{word}"


def test_topic_relevant_zero_is_marked_unknown_not_zero():
    """主题相关性指标口径失效时（0 命中）必须写未知，不得渲染成「0 篇」。

    原因：`_goal_keywords` 切出的是长词组（如「职场新人入职适应期」），
    claim 是短句，二元组 Jaccard 几乎必然为 0 —— 输出「0 篇」会被读成
    「没有任何材料与主题相关」，与「不判定充分性」的职责边界冲突。
    """
    pack = _pack([_ammo("n1", claims=[_claim("试用期第47天在厕所哭")])])
    scope = build_evidence_scope(pack, goal="写一篇共鸣向分享", topic="职场新人入职适应期")
    assert scope["topic_relevant_notes_raw"] == 0
    assert scope["topic_relevant_notes"] == UNKNOWN

    text = format_evidence_scope(scope)
    assert "主题相关来源：未知 篇笔记" in text
    assert "主题相关来源：0 篇笔记" not in text
    assert "不可**读作「没有相关材料」" in text or "不可**读作「没有相关材料」" in text


def test_topic_relevant_nonzero_is_kept():
    pack = _pack([_ammo("n1", claims=[_claim("关卡设计很压抑")])])
    scope = build_evidence_scope(pack, goal="关卡设计", topic="关卡设计")
    assert scope["topic_relevant_notes"] != UNKNOWN


def test_unknown_items_are_marked_not_zero():
    scope = build_evidence_scope(
        _pack([_ammo("n1", claims=[_claim("内容一")])]),
    )
    assert scope["independent_evidence_count"] == UNKNOWN
    assert scope["multi_work_single_note"] == UNKNOWN
    assert scope["repost_or_duplicate_dedup"] == UNKNOWN

    text = format_evidence_scope(scope)
    assert "独立证据数：未知" in text
    assert "一篇笔记内含多部作品/多条独立信息：未知" in text
    # 不可判定项不得被渲染成 0
    assert "独立证据数：0" not in text


def test_source_note_count_never_labelled_as_independent_evidence():
    scope = build_evidence_scope(
        _pack([_ammo("n1", claims=[_claim("内容一")]), _ammo("n2", claims=[_claim("内容二")])]),
    )
    text = format_evidence_scope(scope)
    assert "正文材料来源：2 篇笔记" in text
    assert "独立证据数：未知" in text
    # 不得出现把来源数直接说成独立证据数的表述
    assert "独立证据数：2" not in text


def test_core_claim_flag_is_labelled_with_real_meaning():
    """`is_core_claim` = 作者本人的核心论点，**不代表支持当前创作论点**。"""
    scope = build_evidence_scope(
        _pack([_ammo("n1", claims=[_claim("作者核心论点", core=True)])]),
    )
    text = format_evidence_scope(scope)
    assert "1 篇含作者核心论点标记" in text
    assert "不代表这些论点支持当前创作论点" in text
    # 不得把该标记表述成"支持本文论点的证据"
    assert "支持当前创作论点的证据" not in text


def test_duplicate_estimate_is_labelled_as_rough_only():
    scope = build_evidence_scope(
        _pack([_ammo("n1", claims=[_claim("完全一样的内容"), _claim("完全一样的内容")])]),
    )
    text = format_evidence_scope(scope)
    assert "重复内容去重：未知" in text
    assert "仅提示存在近似表述，不是可靠转载识别" in text


# ── 事实统计 ──────────────────────────────────────────────────────────
def test_counts_sources_and_comment_concentration():
    pack = _pack(
        [
            _ammo("n1", claims=[_claim("甲")], signals=["s1", "s2", "s3"]),
            _ammo("n2", claims=[_claim("乙")], signals=["s4"]),
        ]
    )
    scope = build_evidence_scope(pack, goal="目标", topic="话题", angle="角度")
    assert scope["body_source_notes"] == 2
    assert scope["comment_source_notes"] == 2
    assert scope["comment_signal_total"] == 4
    # 最大单篇占比 = 3/4
    assert scope["max_single_note_comment_share"] == 0.75

    text = format_evidence_scope(scope)
    assert "最大单篇占比 75%" in text


def test_empty_pack_renders_unknown_not_crash():
    scope = build_evidence_scope(_pack([]))
    text = format_evidence_scope(scope)
    assert "正文材料来源：0 篇笔记" in text
    assert "独立证据数：未知" in text


def test_format_empty_scope_returns_fallback_text():
    text = format_evidence_scope(None)
    assert "未知" in text
    assert "证据范围" in text


def test_known_limitations_passed_through():
    scope = build_evidence_scope(
        _pack([_ammo("n1", claims=[_claim("甲")])]),
        opportunity_limitations="仅来自单篇笔记的评论区观察",
    )
    text = format_evidence_scope(scope)
    assert "仅来自单篇笔记的评论区观察" in text


def test_degraded_markers_are_surfaced():
    scope = build_evidence_scope(
        _pack([_ammo("n1", claims=[_claim("甲")])], degraded=["no_bundle:n1"]),
    )
    text = format_evidence_scope(scope)
    assert "素材降级标记" in text
    assert "no_bundle:n1" in text


# ── 不改变既有产出（只读，不做筛选/评分）─────────────────────────────
def test_build_scope_does_not_mutate_pack_or_ammo():
    pack = _pack(
        [
            _ammo("n1", claims=[_claim("甲", core=True)], signals=["s1"]),
            _ammo("n2", claims=[_claim("乙")]),
        ]
    )
    before_notes = [a.note_id for a in pack.notes]
    before_claims = [
        [c.text for c in a.body_analysis.claims] for a in pack.notes if a.body_analysis
    ]
    before_signals = [list(a.audience_signals) for a in pack.notes]

    build_evidence_scope(pack, goal="目标", topic="话题", angle="角度")

    assert [a.note_id for a in pack.notes] == before_notes
    assert [
        [c.text for c in a.body_analysis.claims] for a in pack.notes if a.body_analysis
    ] == before_claims
    assert [list(a.audience_signals) for a in pack.notes] == before_signals


def test_scope_module_has_no_side_effect_imports():
    """evidence_scope 不得引入 Writer / Topic / Opportunity 相关副作用。"""
    src = Path("app/services/evidence_scope.py").read_text(encoding="utf-8")
    for forbidden in (
        "generate_contents",
        "generate_topics",
        "build_content_opportunities",
        "build_writing_ammo",
        "run_direct_content_pipeline",
    ):
        assert forbidden not in src, f"evidence_scope 不应引用 {forbidden}"
