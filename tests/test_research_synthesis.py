"""S2 · 选题研究适配层与主题综合的离线测试。

原则：
- **不发真实 LLM 请求**（全部用 stub / 注入）
- 断言的是「证据边界与计数口径」，不是「让测试通过」
- 绝不为通过测试而修改业务判定

覆盖：
1. 适配层转换正确性（NoteBundle → OwnWorkRecord / SingleNoteCommentAnalysis）
2. 摘录回溯校验（对得上 / 对不上 / 多义）
3. `attribution_ok` 不外泄（审查要求）
4. claims 覆盖校验
5. `CrossWorkObservation` 等价物 → `ResearchFinding` 映射
6. **计数由后端算**，与模型声称不一致时以后端为准
7. 空证据发现被丢弃
8. `confidence_phrase` 分档规则（区分支持证据 / 反证 / 覆盖范围）
9. `comments_used` 语义诚实（不用可用总量冒充实际分析数）
10. 去重顺序（原始 comments_raw 不预先去重）
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.module_b_analysis import (  # noqa: E402
    EvidenceRef,
    SingleNoteCommentAnalysis,
)
from app.models.research_synthesis_contract import (  # noqa: E402
    ResearchClaimItem,
    ResearchSynthesisEvidenceItem,
    ResearchSynthesisFinding,
    ResearchSynthesisOut,
)
from app.models.schemas import (  # noqa: E402
    CommentAnalysisSnapshot,
    NoteBundle,
    ResearchFinding,
    ResearchTopicsResult,
)
from app.services.research.research_synthesis import (  # noqa: E402
    ValidatedFinding,
    bundle_to_comments,
    bundle_to_work,
    build_materials_block,
    build_research_topics_result,
    compute_scope_comment_stats,
    estimate_analyzed_comment_count,
    map_to_research_findings,
    process_synthesis_output,
    snapshot_to_single,
    synthesize_findings,
)


# ── fixtures ────────────────────────────────────────────────────────────────


def _bundle(
    note_id: str = "n1",
    *,
    body: str = "正文内容",
    comments: List[str] | None = None,
    snapshot: CommentAnalysisSnapshot | None = None,
) -> NoteBundle:
    return NoteBundle(
        note_id=note_id,
        title="标题",
        raw_content=body,
        comments_raw=list(comments if comments is not None else ["评论一"]),
        comment_snapshot=snapshot,
    )


def _ev(
    evidence_id: str,
    note_id: str,
    excerpt: str,
    kind: str = "comment",
) -> ResearchSynthesisEvidenceItem:
    return ResearchSynthesisEvidenceItem(
        evidence_id=evidence_id,
        note_id=note_id,
        kind=kind,  # type: ignore[arg-type]
        excerpt=excerpt,
        comment_id=None,
    )


def _claim(text: str, refs: List[str]) -> ResearchClaimItem:
    return ResearchClaimItem(text=text, evidence_refs=refs, polarity="neutral")


# ── 1. 适配层：NoteBundle → OwnWorkRecord ───────────────────────────────────


class TestBundleToWork:
    def test_body_and_title_mapped(self):
        b = _bundle("n1", body="这是正文", comments=["评论A"])
        w = bundle_to_work(b)
        assert w.note_id == "n1"
        assert w.title == "标题"
        assert w.content == "这是正文"
        assert w.body_status == "success"

    def test_empty_body_marked_failed(self):
        b = _bundle("n1", body="   ", comments=["评论A"])
        w = bundle_to_work(b)
        # 正文为空 → body_status=failed，让证据校验拒绝该篇正文证据
        assert w.body_status == "failed"

    def test_comments_mapped_without_dedup(self):
        # 相同文本出现两次 —— 必须**都保留**，不得预先去重
        b = _bundle("n1", comments=["重复评论", "重复评论"])
        w = bundle_to_work(b)
        assert len(w.comments) == 2

    def test_comment_id_is_none(self):
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        assert all(c.comment_id is None for c in w.comments)


class TestBundleToComments:
    def test_no_pre_dedup(self):
        """原始 comments_raw 不得在唯一摘录匹配之前去重。"""
        b = _bundle("n1", comments=["同样的话", "同样的话", "别的话"])
        cs = bundle_to_comments(b)
        assert len(cs) == 3
        assert cs[0].text == cs[1].text

    def test_blank_comments_dropped(self):
        b = _bundle("n1", comments=["  ", "有效", ""])
        cs = bundle_to_comments(b)
        assert len(cs) == 1
        assert cs[0].text == "有效"

    def test_attribution_ok_is_temporary_flag(self):
        """attribution_ok=True 只是适配层内存内的临时兼容标志。"""
        b = _bundle("n1", comments=["评论A"])
        cs = bundle_to_comments(b)
        assert all(c.attribution_ok is True for c in cs)
        # 且不带 attribution_notes（审查要求：无需主动填写）
        assert all(c.attribution_notes == "" for c in cs)


# ── 2. attribution_ok 不外泄 ────────────────────────────────────────────────


class TestAttributionNotLeaked:
    def test_adapted_work_not_persisted_to_evidence(self):
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        # 适配层产出不含 attribution_ok 的证据引用
        ref = EvidenceRef(
            note_id=w.note_id,
            kind="comment",
            comment_id=None,
            excerpt="评论A",
            source="research_bundle",
            verified=True,
        )
        dumped = ref.model_dump()
        assert "attribution_ok" not in dumped
        assert "attribution_notes" not in dumped

    def test_research_evidence_ref_has_no_attribution_field(self):
        """最终证据契约本身就没有归属字段。"""
        from app.models.schemas import ResearchEvidenceRef

        r = ResearchEvidenceRef(note_id="n1", kind="comment", excerpt="x")
        dumped = r.model_dump()
        assert "attribution_ok" not in dumped
        assert "attribution_notes" not in dumped

    def test_scope_attribution_verified_is_false(self):
        result = build_research_topics_result(findings=[], created_at="2026-11-25T10:00:00")
        assert result.scope.evidence_attribution_verified is False
        assert result.scope.evidence_id_dedup_available is False
        assert result.scope.comment_id_available is False

    def test_materials_block_has_no_attribution_flags(self):
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        block = build_materials_block([w], [snapshot_to_single(b)])
        assert "attribution_ok" not in block
        assert "attribution_notes" not in block


# ── 3. 摘录回溯校验 ─────────────────────────────────────────────────────────


class TestExcerptVerification:
    def test_matching_excerpt_accepted(self):
        b = _bundle("n1", body="正文abc", comments=["这是一条评论"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="发现了某方向",
                    why="因为评论里提到了",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "这是一条评论")],
                    counter_evidence=[],
                    claims=[_claim("评论提到某方向", ["ev_01"])],
                    limitations="样本有限",
                )
            ],
            summary="",
        )
        validated, rejects = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        assert len(validated) == 1
        assert len(validated[0].supporting) == 1
        assert validated[0].supporting[0].excerpt == "这是一条评论"

    def test_rewritten_excerpt_rejected(self):
        """改写/概括的摘录不得通过核验。

        语义对齐 Module B：`kind=observation` 且无可核验支持证据时
        **不丢弃发现**（保留但标 `unverifiable`）——
        只有 `kind=fact` 才因无证据被丢弃。
        关键断言：改写的摘录**没有**进入已核验证据集合。
        """
        b = _bundle("n1", comments=["这是一条评论"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="发现了某方向",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "这是一条完全不同的说法")],
                    counter_evidence=[],
                    claims=[],
                    limitations="",
                )
            ]
        )
        validated, _ = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        # 改写的摘录不得进入已核验证据
        assert len(validated) == 1
        assert validated[0].supporting == []
        assert validated[0].unverifiable is True
        # 且拒收原因可追踪
        assert any(
            "not_found" in n for n in validated[0].evidence_reject_notes
        )

    def test_ambiguous_excerpt_rejected(self):
        """多义摘录必须拒收 —— 这正是不能预先去重的原因。

        若适配层预先去重（只剩一条「重复」），摘录会变成唯一命中 →
        绕过「多义即拒收」闸门。本测试锁住这个边界。
        """
        b = _bundle("n1", comments=["重复", "重复"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="o",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "重复")],
                    counter_evidence=[],
                    claims=[],
                    limitations="",
                )
            ]
        )
        validated, _ = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        # 多义 → locate_comment 返回 None → 无已核验支持证据
        assert len(validated) == 1
        assert validated[0].supporting == []

    def test_wrong_note_id_rejected(self):
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="o",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "nX", "评论A")],
                    counter_evidence=[],
                    claims=[],
                    limitations="",
                )
            ]
        )
        validated, _ = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        # note_id 不在 allowed → 证据被拒
        assert len(validated) == 1
        assert validated[0].supporting == []


class TestCrossWorkLocation:
    """跨篇唯一定位的显式入口（复用 module_b_evidence）。"""

    def test_unique_excerpt_located(self):
        from app.services.research.research_synthesis import (
            locate_excerpt_in_materials,
        )

        b1 = _bundle("n1", comments=["第一条评论"])
        b2 = _bundle("n2", comments=["第二条评论"])
        works = [bundle_to_work(b1), bundle_to_work(b2)]
        hit = locate_excerpt_in_materials("第二条评论", works)
        assert hit is not None
        assert hit[0] == "n2"
        assert hit[1] == "comment"

    def test_ambiguous_excerpt_returns_none(self):
        """多义 → None（禁止默认第一篇）。"""
        from app.services.research.research_synthesis import (
            locate_excerpt_in_materials,
        )

        b1 = _bundle("n1", comments=["同样的话"])
        b2 = _bundle("n2", comments=["同样的话"])
        works = [bundle_to_work(b1), bundle_to_work(b2)]
        assert locate_excerpt_in_materials("同样的话", works) is None

    def test_absent_excerpt_returns_none(self):
        from app.services.research.research_synthesis import (
            locate_excerpt_in_materials,
        )

        b1 = _bundle("n1", comments=["第一条评论"])
        works = [bundle_to_work(b1)]
        assert locate_excerpt_in_materials("不存在的话", works) is None

    def test_body_excerpt_verified(self):
        b = _bundle("n1", body="这是一段正文内容", comments=[])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="o",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[
                        _ev("ev_01", "n1", "这是一段正文内容", kind="body")
                    ],
                    counter_evidence=[],
                    claims=[],
                    limitations="",
                )
            ]
        )
        validated, _ = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        assert len(validated) == 1
        assert validated[0].supporting[0].kind == "body"


# ── 4. 单篇允许 / 事实必须有证据 ────────────────────────────────────────────


class TestSingleNoteAllowed:
    def test_single_note_finding_accepted(self):
        """单篇材料允许形成发现（Module B 是 >=2，选题研究是 >=1）。"""
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="单篇方向",
                    observation="这篇笔记里出现了某讨论方向",
                    why="评论里提到了",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "评论A")],
                    counter_evidence=[],
                    claims=[_claim("评论提到某方向", ["ev_01"])],
                    limitations="",
                )
            ]
        )
        validated, _ = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        assert len(validated) == 1
        assert len(validated[0].note_ids) == 1

    def test_fact_without_evidence_dropped(self):
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="o",
                    why="w",
                    kind="fact",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "对不上的摘录")],
                    counter_evidence=[],
                    claims=[],
                    limitations="",
                )
            ]
        )
        validated, rejects = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        assert len(validated) == 0
        assert "fact_without_verifiable_evidence" in rejects

    def test_empty_observation_dropped(self):
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="   ",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "评论A")],
                    counter_evidence=[],
                    claims=[],
                    limitations="",
                )
            ]
        )
        validated, rejects = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        assert len(validated) == 0
        assert "empty_observation" in rejects


# ── 5. claims 覆盖校验 ──────────────────────────────────────────────────────


class TestClaimsCoverage:
    def test_dangling_claim_ref_noted_but_finding_kept(self):
        """claims 结构问题**不丢弃发现**，只记 notes。"""
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="o",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "评论A")],
                    counter_evidence=[],
                    claims=[_claim("断言", ["ev_99"])],  # 悬空引用
                    limitations="",
                )
            ]
        )
        validated, _ = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        assert len(validated) == 1
        assert validated[0].claims_coverage_passed is False
        assert any(
            "DANGLING_EVIDENCE_REF" in n
            for n in validated[0].claims_coverage_notes
        )

    def test_evidence_rejects_not_mixed_into_coverage_notes(self):
        """证据层拒收原因不得混进 claims_coverage_notes。

        否则 `classify_claims_coverage` 会因 notes 非空直接判 failed，
        把「证据拒收」误报成「claims 结构失败」。
        """
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="o",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[
                        _ev("ev_01", "n1", "评论A"),
                        _ev("ev_02", "n1", "对不上的摘录"),
                    ],
                    counter_evidence=[],
                    claims=[_claim("断言", ["ev_01"])],
                    limitations="",
                )
            ]
        )
        validated, _ = process_synthesis_output(
            out, works=[w], allowed_note_ids={"n1"}
        )
        assert len(validated) == 1
        # 证据拒收原因在 evidence_reject_notes
        assert any(
            "excerpt_not_found" in n or "not_found" in n
            for n in validated[0].evidence_reject_notes
        )
        # claims_coverage_notes 只含结构问题，此处应为空
        assert not any(
            "excerpt_not_found" in n
            for n in validated[0].claims_coverage_notes
        )
        assert validated[0].claims_coverage_passed is True


# ── 6. 映射层与计数口径 ─────────────────────────────────────────────────────


def _validated(
    *,
    supporting: List[EvidenceRef],
    counter: List[EvidenceRef] | None = None,
    title: str = "发现标题",
    observation: str = "发现正文",
    why: str = "因为有证据",
    note_ids: List[str] | None = None,
    limitations: str = "",
    claims: List[Any] | None = None,
    kind: str = "observation",
) -> ValidatedFinding:
    return ValidatedFinding(
        title=title,
        observation=observation,
        why=why,
        kind=kind,  # type: ignore[arg-type]
        note_ids=note_ids or ["n1"],
        supporting=supporting,
        counter=counter or [],
        claims=claims if claims is not None else [_claim("c", ["ev_01"])],
        limitations=limitations,
        unverifiable=not supporting,
        claims_coverage_passed=True,
        claims_coverage_notes=[],
        evidence_reject_notes=[],
    )


def _eref(note_id: str, excerpt: str, kind: str = "comment", eid: str = "ev_01"):
    return EvidenceRef(
        note_id=note_id,
        kind=kind,  # type: ignore[arg-type]
        comment_id=None,
        excerpt=excerpt,
        source="research_bundle",
        verified=True,
        evidence_id=eid,
    )


class TestMappingAndCounts:
    def test_counts_recomputed_by_backend(self):
        """计数由后端从 evidence 重算。"""
        f = _validated(
            supporting=[
                _eref("n1", "摘录一"),
                _eref("n2", "摘录二"),
                _eref("n1", "摘录三"),
            ]
        )
        out = map_to_research_findings([f])
        assert len(out) == 1
        r = out[0]
        assert r.note_count == 2  # 去重 note_id
        assert r.evidence_count == 3
        assert r.comment_evidence_count == 3

    def test_model_claimed_counts_ignored(self):
        """模型声称的计数不得被采信 —— 契约里根本没有这些字段。"""
        f = _validated(supporting=[_eref("n1", "唯一摘录")])
        out = map_to_research_findings([f])
        assert out[0].note_count == 1
        assert out[0].evidence_count == 1

    def test_duplicate_evidence_deduped_after_validation(self):
        f = _validated(
            supporting=[
                _eref("n1", "同样摘录"),
                _eref("n1", "同样摘录"),
            ]
        )
        out = map_to_research_findings([f])
        assert out[0].evidence_count == 1

    def test_title_kept_when_present(self):
        f = _validated(supporting=[_eref("n1", "x")], title="清晰标题")
        out = map_to_research_findings([f])
        assert out[0].title == "清晰标题"

    def test_title_falls_back_to_observation_first_sentence(self):
        """title 缺失 → 后端用 observation 首句兜底（不从 claims 拼接）。"""
        f = _validated(
            supporting=[_eref("n1", "x")],
            title="",
            observation="材料中出现了入门选听方向。这个方向关注度上升。",
        )
        out = map_to_research_findings([f])
        assert out[0].title == "材料中出现了入门选听方向"

    def test_why_comes_from_model_not_claims(self):
        f = _validated(
            supporting=[_eref("n1", "x")],
            why="证据显示这是主要关注点",
            claims=[_claim("完全不同的话", ["ev_01"])],
        )
        out = map_to_research_findings([f])
        assert out[0].why == "证据显示这是主要关注点"

    def test_single_note_scope_hint(self):
        f = _validated(supporting=[_eref("n1", "x")], note_ids=["n1"])
        out = map_to_research_findings([f])
        assert "单篇材料" in out[0].scope_hint
        assert "不构成跨帖共性" in out[0].scope_hint

    def test_multi_note_scope_hint(self):
        f = _validated(
            supporting=[_eref("n1", "x"), _eref("n2", "y")],
            note_ids=["n1", "n2"],
        )
        out = map_to_research_findings([f])
        assert "多篇材料" in out[0].scope_hint


class TestCrossPostOverreachGuard:
    """单篇材料不得推广为跨帖共性 —— 程序性兜底（不只靠 Prompt）。"""

    def test_single_note_overreach_detected(self):
        from app.services.research.research_synthesis import (
            detect_cross_post_overreach,
        )

        hits = detect_cross_post_overreach(
            "多篇笔记共同显示读者普遍关心入门问题", declared_note_count=1
        )
        assert "多篇" in hits
        assert "普遍" in hits

    def test_multi_note_not_checked(self):
        """多篇材料不做共性措辞检查（正常表述即可）。"""
        from app.services.research.research_synthesis import (
            detect_cross_post_overreach,
        )

        hits = detect_cross_post_overreach(
            "多篇笔记共同显示读者关心入门问题", declared_note_count=3
        )
        assert hits == []

    def test_overreach_written_into_limitations(self):
        f = _validated(
            supporting=[_eref("n1", "x")],
            note_ids=["n1"],
            observation="多篇笔记共同显示读者普遍关心入门问题",
        )
        out = map_to_research_findings([f])
        assert "超出单篇材料支持范围" in out[0].limitations

    def test_no_overreach_no_warning(self):
        f = _validated(
            supporting=[_eref("n1", "x")],
            note_ids=["n1"],
            observation="这篇笔记的评论里出现了入门选听方向的讨论",
        )
        out = map_to_research_findings([f])
        assert "超出单篇材料支持范围" not in out[0].limitations

    def test_original_text_not_rewritten(self):
        """后端只暴露冲突，不改写模型原文。"""
        original = "多篇笔记共同显示读者普遍关心入门问题"
        f = _validated(
            supporting=[_eref("n1", "x")],
            note_ids=["n1"],
            observation=original,
        )
        out = map_to_research_findings([f])
        assert out[0].finding == original

    def test_title_overreach_detected(self):
        """标题越界必须被检出（标题最可能被单独展示）—— 审查 J-3 G-3。"""
        f = _validated(
            supporting=[_eref("n1", "x")],
            note_ids=["n1"],
            title="读者普遍关心的入门问题",
            observation="这篇笔记的评论里出现了入门选听方向的讨论",
        )
        out = map_to_research_findings([f])
        assert "超出单篇材料支持范围" in out[0].limitations
        assert "标题" in out[0].limitations

    def test_why_overreach_detected(self):
        """判断依据越界必须被检出。"""
        f = _validated(
            supporting=[_eref("n1", "x")],
            note_ids=["n1"],
            observation="这篇笔记里出现了入门选听方向的讨论",
            why="多篇笔记都出现了这类讨论",
        )
        out = map_to_research_findings([f])
        assert "超出单篇材料支持范围" in out[0].limitations
        assert "判断依据" in out[0].limitations

    def test_multi_field_hits_all_reported(self):
        """多个字段同时越界 → 都应被指出。"""
        f = _validated(
            supporting=[_eref("n1", "x")],
            note_ids=["n1"],
            title="普遍关注的方向",
            observation="读者普遍关心的问题",
            why="跨帖都能看到",
        )
        out = map_to_research_findings([f])
        lim = out[0].limitations
        assert "标题" in lim
        assert "发现正文" in lim
        assert "判断依据" in lim

    def test_summary_overreach_goes_to_global_limitations(self):
        """顶层 summary 越界 → 写入**全局** limitations（方案 A）。"""
        from app.services.research.research_synthesis import (
            build_research_topics_result,
        )

        result = build_research_topics_result(
            findings=[],
            summary="多篇笔记共同显示读者普遍关心入门问题",
            notes_used=1,
            created_at="2026-11-25T10:00:00",
        )
        joined = " ".join(result.limitations)
        assert "总体概括" in joined
        assert "超出单篇材料支持范围" in joined

    def test_summary_overreach_skipped_when_multi_note(self):
        """多篇材料不做全局越界告警。"""
        from app.services.research.research_synthesis import (
            build_research_topics_result,
        )

        result = build_research_topics_result(
            findings=[],
            summary="多篇笔记共同显示读者普遍关心入门问题",
            notes_used=5,
            created_at="2026-11-25T10:00:00",
        )
        joined = " ".join(result.limitations)
        assert "超出单篇材料支持范围" not in joined

    def test_multi_field_detector_returns_per_field(self):
        from app.services.research.research_synthesis import (
            detect_cross_post_overreach_in_fields,
        )

        hits = detect_cross_post_overreach_in_fields(
            {
                "title": "普遍关注",
                "observation": "正常表述，不含越界措辞",
                "why": "",
            },
            declared_note_count=1,
        )
        assert "title" in hits
        assert "observation" not in hits
        assert "why" not in hits


# ── 7. confidence_phrase 分档（区分支持 / 反证 / 覆盖） ─────────────────────


class TestConfidencePhrase:
    def test_single_note_insufficient(self):
        f = _validated(supporting=[_eref("n1", "a"), _eref("n1", "b")])
        out = map_to_research_findings([f])
        assert out[0].confidence_phrase == "目前证据不足"
        assert out[0].evidence_strength == "weak"

    def test_two_notes_limited(self):
        f = _validated(
            supporting=[_eref("n1", "a"), _eref("n2", "b")]
        )
        out = map_to_research_findings([f])
        assert out[0].confidence_phrase == "证据有限"
        assert out[0].evidence_strength == "medium"

    def test_four_notes_eight_evidence_sufficient(self):
        supports = [
            _eref("n1", "a", eid="ev_01"),
            _eref("n1", "b", eid="ev_02"),
            _eref("n2", "c", eid="ev_03"),
            _eref("n2", "d", eid="ev_04"),
            _eref("n3", "e", eid="ev_05"),
            _eref("n3", "f", eid="ev_06"),
            _eref("n4", "g", eid="ev_07"),
            _eref("n4", "h", eid="ev_08"),
        ]
        f = _validated(supporting=supports, note_ids=["n1", "n2", "n3", "n4"])
        out = map_to_research_findings([f])
        assert out[0].confidence_phrase == "证据相对充分"
        assert out[0].evidence_strength == "strong"

    def test_counter_evidence_downgrades_regardless_of_volume(self):
        """存在反证 → 无论支持证据多少都不得升为「证据相对充分」。"""
        supports = [
            _eref("n1", "a", eid="ev_01"),
            _eref("n1", "b", eid="ev_02"),
            _eref("n2", "c", eid="ev_03"),
            _eref("n2", "d", eid="ev_04"),
            _eref("n3", "e", eid="ev_05"),
            _eref("n3", "f", eid="ev_06"),
            _eref("n4", "g", eid="ev_07"),
            _eref("n4", "h", eid="ev_08"),
        ]
        f = _validated(
            supporting=supports,
            counter=[_eref("n1", "反例", eid="ev_09")],
            note_ids=["n1", "n2", "n3", "n4"],
        )
        out = map_to_research_findings([f])
        assert out[0].confidence_phrase == "证据有限（存在反例）"
        assert out[0].evidence_strength == "medium"

    def test_single_note_with_many_excerpts_still_insufficient(self):
        """单篇材料即使摘录很多也不构成跨材料覆盖。

        注：`max_evidence_per_finding` 默认 5，证据会被裁剪 ——
        这正是本测试要锁住的点：**摘录多不等于覆盖广**。
        """
        supports = [
            _eref("n1", "摘录%d" % i, eid="ev_%02d" % i) for i in range(10)
        ]
        f = _validated(supporting=supports, note_ids=["n1"])
        out = map_to_research_findings([f])
        # 证据按上限裁剪，但**覆盖范围**仍只有 1 篇
        assert out[0].evidence_count == 5
        assert out[0].note_count == 1
        # 关键：不得因摘录多就升档
        assert out[0].confidence_phrase == "目前证据不足"
        assert out[0].evidence_strength == "weak"

    def test_next_actions_single_note_asks_supplement(self):
        f = _validated(supporting=[_eref("n1", "a")])
        out = map_to_research_findings([f])
        assert any("补充采集" in a for a in out[0].next_actions)

    def test_next_actions_counter_mentions_counter(self):
        f = _validated(
            supporting=[_eref("n1", "a"), _eref("n2", "b")],
            counter=[_eref("n1", "反例", eid="ev_09")],
        )
        out = map_to_research_findings([f])
        assert any("反例" in a for a in out[0].next_actions)

    def test_next_actions_many_notes_allows_creation(self):
        """达到「证据相对充分」（≥4 篇 **且** ≥8 条）才建议进入创作（审查 J-4）。"""
        supports = [
            _eref("n%d" % i, "摘录%d" % i, eid="ev_%02d" % i) for i in range(1, 5)
        ]
        # 4 篇但只有 4 条 → 未达充分标准 → 不应无条件建议进入创作
        f = _validated(supporting=supports, note_ids=["n1", "n2", "n3", "n4"])
        out = map_to_research_findings([f])
        assert out[0].confidence_phrase == "证据有限"
        assert not any("可基于此方向进入创作" == a for a in out[0].next_actions)
        # 必须明确标注覆盖有限
        assert any("覆盖有限" in a for a in out[0].next_actions)

    def test_next_actions_sufficient_evidence_allows_creation(self):
        """≥4 篇 且 ≥8 条 → 证据相对充分 → 可进入创作。"""
        supports = [
            _eref("n1", "a", eid="ev_01"),
            _eref("n1", "b", eid="ev_02"),
            _eref("n2", "c", eid="ev_03"),
            _eref("n2", "d", eid="ev_04"),
            _eref("n3", "e", eid="ev_05"),
            _eref("n3", "f", eid="ev_06"),
            _eref("n4", "g", eid="ev_07"),
            _eref("n4", "h", eid="ev_08"),
        ]
        f = _validated(supporting=supports, note_ids=["n1", "n2", "n3", "n4"])
        out = map_to_research_findings([f])
        assert out[0].confidence_phrase == "证据相对充分"
        assert any("可基于此方向进入创作" == a for a in out[0].next_actions)


class TestEvidenceTierConsistency:
    """置信措辞 / 证据强度 / 下一步建议必须基于**同一档位**（审查 J-4 / J-6）。"""

    def test_counter_only_is_weak_not_medium(self):
        """只有反例、没有支持证据 → 不得因存在分歧就判 medium（审查 J-6）。"""
        f = _validated(
            supporting=[],
            counter=[_eref("n1", "反例", eid="ev_09")],
            note_ids=["n1"],
        )
        out = map_to_research_findings([f])
        assert out[0].evidence_strength == "weak"
        assert out[0].confidence_phrase == "目前证据不足"
        assert any("反例" in a for a in out[0].next_actions)

    def test_counter_with_support_is_medium(self):
        """有支持证据 + 有反例 → medium（有实质讨论、结论有边界）。"""
        f = _validated(
            supporting=[_eref("n1", "支持", eid="ev_01")],
            counter=[_eref("n2", "反例", eid="ev_09")],
            note_ids=["n1", "n2"],
        )
        out = map_to_research_findings([f])
        assert out[0].evidence_strength == "medium"
        assert out[0].confidence_phrase == "证据有限（存在反例）"

    def test_no_support_no_counter_is_weak(self):
        f = _validated(supporting=[], counter=[], note_ids=["n1"])
        out = map_to_research_findings([f])
        assert out[0].evidence_strength == "weak"
        assert out[0].confidence_phrase == "目前证据不足"

    def test_phrase_and_strength_never_conflict(self):
        """措辞与强度不得错配（弱 → weak；充分 → strong）。"""
        cases = [
            ([], [], "目前证据不足", "weak"),
            ([_eref("n1", "a")], [], "目前证据不足", "weak"),
            ([_eref("n1", "a"), _eref("n2", "b")], [], "证据有限", "medium"),
            (
                [_eref("n1", "a"), _eref("n2", "b")],
                [_eref("n1", "c", eid="ev_09")],
                "证据有限（存在反例）",
                "medium",
            ),
        ]
        for supports, counters, phrase, strength in cases:
            f = _validated(supporting=supports, counter=counters)
            out = map_to_research_findings([f])
            assert out[0].confidence_phrase == phrase
            assert out[0].evidence_strength == strength


# ── 8. comments_used 语义诚实 ──────────────────────────────────────────────


class TestCommentsUsedSemantics:
    def test_no_snapshot_returns_zero(self):
        b = _bundle("n1", comments=["评论A", "评论B", "评论C"])
        single = snapshot_to_single(b)
        assert single.status == "skipped"
        # 不得用可用评论总量冒充实际分析数量
        assert single.comments_used == 0
        assert single.comments_fetched == 3

    def test_estimated_from_quote_source_index(self):
        """golden_quote_sources 是 0 起下标 → 下界 = 最大下标 + 1。"""
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quotes=["第三条评论"],
            golden_quote_sources=[3],
        )
        assert estimate_analyzed_comment_count(snap) == 4

    def test_estimated_from_consensus_claims(self):
        """consensus_claims.source_indices 也是 0 起下标。"""
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            consensus_claims=[
                {"text": "a", "source_indices": [5]},
                {"text": "b", "source_indices": [2]},
            ],
        )
        assert estimate_analyzed_comment_count(snap) == 6

    def test_not_available_comment_total(self):
        """没有位置索引时返回 0，而不是「可用评论总数」。"""
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
        )
        b = _bundle("n1", comments=["c1", "c2", "c3", "c4"], snapshot=snap)
        single = snapshot_to_single(b)
        assert single.comments_used == 0
        assert single.comments_fetched == 4
        # 关键：comments_used 绝不能等于可用总量
        assert single.comments_used != single.comments_fetched


class TestIndexValidityGuard:
    """越界 / 非法索引不得抬高下界（审查 J-1）。"""

    def test_out_of_range_index_ignored(self):
        """索引超出可用评论数 → 忽略，不得抬高下界。"""
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quote_sources=[999],
        )
        assert estimate_analyzed_comment_count(snap, available_comments=3) == 0

    def test_out_of_range_index_ignored_with_available(self):
        """可用 3 条时，索引 2 有效、索引 999 无效 → 下界 3。"""
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quote_sources=[2, 999],
        )
        assert estimate_analyzed_comment_count(snap, available_comments=3) == 3

    def test_hard_cap_50_enforced(self):
        """硬上限 50：索引 60 无效（即使可用评论数很大）。"""
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quote_sources=[60],
        )
        assert estimate_analyzed_comment_count(snap, available_comments=100) == 0

    def test_negative_index_ignored(self):
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quote_sources=[-5],
        )
        assert estimate_analyzed_comment_count(snap, available_comments=10) == 0

    def test_non_int_index_rejected_by_schema(self):
        """非 int 索引在 Pydantic 层就被拒绝（`List[int]`）。

        因此真实链路不会出现非 int 下标；`estimate_analyzed_comment_count`
        里的 `except (TypeError, ValueError)` 是防御性冗余。
        """
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CommentAnalysisSnapshot(
                discussion_topic="t",
                consensus="c",
                controversy="v",
                audience_dislikes="d",
                core_viewpoints=["x"],
                sentiment_trend="s",
                golden_quote_sources=["abc"],
            )

    def test_consensus_claim_out_of_range_ignored(self):
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            consensus_claims=[{"text": "a", "source_indices": [999]}],
        )
        assert estimate_analyzed_comment_count(snap, available_comments=5) == 0

    def test_snapshot_to_single_applies_guard(self):
        """适配层调用时也必须走校验。"""
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quote_sources=[999],
        )
        b = _bundle("n1", comments=["c1", "c2", "c3"], snapshot=snap)
        single = snapshot_to_single(b)
        assert single.comments_used == 0
        assert single.comments_fetched == 3


class TestMaterialsBlockCounts:
    """材料块必须区分「历史快照分析范围下界」与「本轮展示条数」（审查 J-2）。"""

    def _block(self, comments_count: int, lower_bound: int) -> str:
        snap = CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="v",
            audience_dislikes="d",
            core_viewpoints=["x"],
            sentiment_trend="s",
            golden_quote_sources=[lower_bound - 1] if lower_bound else [],
        )
        b = _bundle(
            "n1",
            comments=["评论%d" % i for i in range(comments_count)],
            snapshot=snap,
        )
        w = bundle_to_work(b)
        single = snapshot_to_single(b)
        # 覆盖下界为指定值
        single.comments_used = lower_bound
        return build_materials_block([w], [single])

    def test_both_counts_present(self):
        block = self._block(comments_count=30, lower_bound=30)
        assert "comments_analyzed_lower_bound=30" in block
        assert "comments_shown=12" in block

    def test_shown_capped_at_limit(self):
        block = self._block(comments_count=30, lower_bound=30)
        assert "comments_shown=12" in block
        # 实际列出的评论条数也应是 12
        listed = [ln for ln in block.splitlines() if ln.startswith("- 评论")]
        assert len(listed) == 12

    def test_note_explains_difference(self):
        """必须明写两者区别，禁止把展示样本当成分析范围代表。"""
        block = self._block(comments_count=30, lower_bound=30)
        assert "comments_count_note=" in block
        assert "历史评论分析快照" in block
        assert "不得" in block
        assert "代表样本" in block

    def test_does_not_claim_analyzed_this_round(self):
        """不得暗示本轮综合器看到了全部历史分析评论。"""
        block = self._block(comments_count=30, lower_bound=30)
        assert "本次分析了" not in block
        assert "本轮未重跑" in block

    def test_no_attribution_flags_in_block(self):
        block = self._block(comments_count=5, lower_bound=5)
        assert "attribution_ok" not in block
        assert "attribution_notes" not in block


# ── 9. claims coverage 的 created_at 硬约束 ────────────────────────────────


class TestClaimsCoverageCreatedAt:
    def test_created_at_required_to_avoid_not_attempted(self):
        """created_at 未显式传 → 静默退化为 not_attempted（必须避免）。"""
        from app.services.module_b_claims_coverage import classify_claims_coverage

        obs = [
            {
                "claims": [_claim("c", ["ev_01"])],
                "claims_coverage_passed": True,
                "claims_coverage_notes": [],
            }
        ]
        # 显式传当前时间 → 正常判定
        state = classify_claims_coverage(
            obs, created_at="2026-11-25T10:00:00", step_attempted=True
        )
        assert state == "passed"

    def test_missing_created_at_degrades(self):
        """反事实验证：不传 created_at 会退化为 not_attempted。"""
        from app.services.module_b_claims_coverage import classify_claims_coverage

        obs = [
            {
                "claims": [_claim("c", ["ev_01"])],
                "claims_coverage_passed": True,
                "claims_coverage_notes": [],
            }
        ]
        state = classify_claims_coverage(obs, created_at=None, step_attempted=True)
        assert state == "not_attempted"

    def test_synthesize_passes_created_at(self):
        """synthesize_findings 必须把 created_at 透传给 coverage 判定。"""
        from langchain_core.messages import AIMessage

        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        out = ResearchSynthesisOut(
            findings=[
                ResearchSynthesisFinding(
                    title="T",
                    observation="o",
                    why="w",
                    kind="observation",
                    note_ids=["n1"],
                    supporting_evidence=[_ev("ev_01", "n1", "评论A")],
                    counter_evidence=[],
                    claims=[_claim("断言", ["ev_01"])],
                    limitations="",
                )
            ]
        )

        class _StubLLM:
            def invoke(self, prompt):
                return AIMessage(content=out.model_dump_json())

        findings, obs, _summary = synthesize_findings(
            works=[w],
            singles=[snapshot_to_single(b)],
            allowed_note_ids={"n1"},
            created_at="2026-11-25T10:00:00",
            llm=_StubLLM(),
        )
        assert obs["parse_error"] is None
        assert obs["claims_coverage_state"] == "passed"
        assert len(findings) == 1

    def test_synthesize_without_llm_returns_empty(self):
        b = _bundle("n1", comments=["评论A"])
        w = bundle_to_work(b)
        findings, obs, _summary = synthesize_findings(
            works=[w],
            singles=[snapshot_to_single(b)],
            allowed_note_ids={"n1"},
            created_at="2026-11-25T10:00:00",
            llm=None,
        )
        assert findings == []
        assert obs["llm_called"] is False


# ── 10. 组装层的能力边界披露 ────────────────────────────────────────────────


class TestResultAssembly:
    def test_scope_and_limitations_disclose_limits(self):
        result = build_research_topics_result(
            findings=[],
            summary="s",
            notes_used=2,
            comments_analyzed=5,
            created_at="2026-11-25T10:00:00",
        )
        assert result.scope.sampling == "engagement_order"
        assert result.scope.evidence_attribution_verified is False
        joined = " ".join(result.limitations)
        assert "互动量" in joined
        assert "归属" in joined

    def test_result_is_pydantic_serializable(self):
        result = build_research_topics_result(
            findings=[], created_at="2026-11-25T10:00:00"
        )
        dumped = result.model_dump(mode="json")
        assert dumped["scope"]["evidence_attribution_verified"] is False
        # 不应出现 attribution_ok
        assert "attribution_ok" not in str(dumped)


# ── 11. 契约严格性 ──────────────────────────────────────────────────────────


class TestContractStrictness:
    def test_unknown_field_rejected(self):
        """extra=forbid：未定义字段导致解析失败（防字段漂移）。"""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            ResearchSynthesisOut.model_validate(
                {
                    "findings": [],
                    "summary": "",
                    "insufficient_reason": "",
                    "involved_note_ids": ["n1"],  # 漂移字段名
                }
            )

    def test_title_and_why_are_explicit_fields(self):
        f = ResearchSynthesisFinding(
            title="标题",
            observation="观察",
            why="理由",
        )
        assert f.title == "标题"
        assert f.why == "理由"


# ══════════════════════════════════════════════════════════════════════════
# S3-B · 结果契约与映射补全
#
# 覆盖审查的 8 条验收不变量 + 5 项修正的定向测试：
#   A. comments_analyzed_lower_bound 三态（判据 = status）
#   B. 档位判定与展示数量的区分
#   C. comments_shown 与真实展示一致
#   D. 正反证据跨列表重复（两侧都保留）
#   E. summary 两态
#   F. 追溯能力边界常量 + D1 约束
#   G. 裁剪一致性
# ══════════════════════════════════════════════════════════════════════════


def _single(
    note_id: str,
    *,
    status: str = "success",
    comments_used: int = 0,
) -> SingleNoteCommentAnalysis:
    """构造 `SingleNoteCommentAnalysis`（用于范围统计测试）。"""
    return SingleNoteCommentAnalysis(
        note_id=note_id,
        title="标题",
        status=status,  # type: ignore[arg-type]
        comments_used=comments_used,
        comments_fetched=0,
    )


class TestS3BSupportingCounterSeparation:
    """D1 · 正反证据分离（验收不变量 1 / 2 / 3）"""

    def test_supporting_and_counter_separated(self):
        """3 条支持 + 2 条反例 → 结果明确区分 3 和 2。"""
        supports = [
            _eref("n%d" % i, "支持摘录%d" % i, eid="ev_s%d" % i) for i in range(1, 4)
        ]
        counters = [
            _eref("n%d" % i, "反例摘录%d" % i, eid="ev_c%d" % i) for i in range(1, 3)
        ]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f])
        r = out[0]
        assert len(r.supporting_evidence) == 3
        assert len(r.counter_evidence) == 2
        assert r.supporting_evidence_count == 3

    def test_merged_list_equals_sum_of_sides(self):
        """合并列表长度 == 两侧长度之和（结构性一致）。"""
        supports = [_eref("n1", "支持", eid="ev_s1")]
        counters = [_eref("n2", "反例", eid="ev_c1")]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f])
        r = out[0]
        assert len(r.evidence) == len(r.supporting_evidence) + len(r.counter_evidence)

    def test_counts_recomputable(self):
        """所有计数都能从后端实际数据复核。"""
        supports = [
            _eref("n1", "支持一", eid="ev_s1"),
            _eref("n2", "支持二", eid="ev_s2"),
        ]
        counters = [_eref("n2", "反例一", eid="ev_c1")]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f])
        r = out[0]
        assert r.evidence_count == 3
        assert r.note_count == 2
        assert r.comment_evidence_count == 3
        assert r.supporting_note_count == 2

    def test_supporting_count_excludes_counter(self):
        """支持证据数不得把反例算进去。"""
        supports = [_eref("n1", "支持", eid="ev_s1")]
        counters = [_eref("n1", "反例", eid="ev_c1")]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f])
        r = out[0]
        assert r.supporting_evidence_count == 1
        assert r.evidence_count == 2


class TestS3BKindPreserved:
    """D1 · kind 保留（验收不变量 4）"""

    @pytest.mark.parametrize("kind", ["fact", "observation", "hypothesis"])
    def test_kind_preserved(self, kind):
        f = _validated(
            supporting=[_eref("n1", "支持", eid="ev_s1")], kind=kind
        )
        out = map_to_research_findings([f])
        assert out[0].kind == kind

    def test_kind_none_for_legacy(self):
        """旧数据缺 kind → None，**不得**擅自归类为 observation。"""
        f = _validated(supporting=[_eref("n1", "支持", eid="ev_s1")])
        object.__setattr__(f, "kind", None)
        out = map_to_research_findings([f])
        assert out[0].kind is None

    def test_kind_invalid_becomes_none(self):
        f = _validated(supporting=[_eref("n1", "支持", eid="ev_s1")])
        object.__setattr__(f, "kind", "bogus_kind")
        out = map_to_research_findings([f])
        assert out[0].kind is None


class TestS3BScopeCommentStats:
    """修正 1 + 修正 3 · 评论范围统计口径"""

    def test_lower_bound_none_when_no_success_record(self):
        """全部 skipped → None（**不是 0**）。"""
        works = [bundle_to_work(_bundle("n1", comments=["c1"]))]
        singles = [_single("n1", status="skipped", comments_used=0)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] is None

    def test_lower_bound_none_when_no_single_at_all(self):
        """无对应记录 → None。"""
        works = [bundle_to_work(_bundle("n1", comments=["c1"]))]
        stats = compute_scope_comment_stats(works, [])
        assert stats["comments_analyzed_lower_bound"] is None

    def test_lower_bound_success_zero_is_unknown_not_confirmed(self):
        """status=success 且 comments_used=0 → **无法推断**（None，不是 0）。

        ⚠️ **S4 有限 Bug Fix 的语义修正**：

        `status == "success"` 只说明**有分析快照**，**不代表分析数量可以被确认**。
        `estimate_analyzed_comment_count()` 的契约明写「返回 0 表示**无从推断**」，
        而历史快照存在 `golden_quote_sources` 全空的形态，会产出
        `success` + `comments_used == 0` —— 那是**未知**，不是「确认为 0」。

        ⇒ 全部材料都无法确认正数下界时，返回 **None**（不得返回一个
        看似准确的 0，让用户误解证据范围）。
        """
        works = [bundle_to_work(_bundle("n1", comments=["c1"]))]
        singles = [_single("n1", status="success", comments_used=0)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] is None

    def test_lower_bound_success_zero_excluded_from_partial_sum(self):
        """部分 success+0 + 部分正数 → 只算正数之和（未知项不并入）。"""
        works = [
            bundle_to_work(_bundle("n1", comments=["c1"])),
            bundle_to_work(_bundle("n2", comments=["c2"])),
        ]
        singles = [
            _single("n1", status="success", comments_used=8),
            _single("n2", status="success", comments_used=0),
        ]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] == 8

    def test_lower_bound_partial_known(self):
        """部分已知部分未知 → 已知之和（保留下界语义）。"""
        works = [
            bundle_to_work(_bundle("n1", comments=["c1"])),
            bundle_to_work(_bundle("n2", comments=["c2"])),
        ]
        singles = [
            _single("n1", status="success", comments_used=10),
            _single("n2", status="skipped", comments_used=0),
        ]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] == 10

    def test_skipped_zero_not_counted_as_confirmed(self):
        """failed 的 0 是缺省值，不得当作「确认为 0」并入下界。"""
        works = [
            bundle_to_work(_bundle("n1", comments=["c1"])),
            bundle_to_work(_bundle("n2", comments=["c2"])),
        ]
        singles = [
            _single("n1", status="success", comments_used=5),
            _single("n2", status="failed", comments_used=0),
        ]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] == 5

    def test_scope_shown_matches_materials_block(self):
        """`comments_shown` == 材料块实际列出的评论条数总和。"""
        works = [
            bundle_to_work(_bundle("n1", comments=["a1", "a2", "a3"])),
            bundle_to_work(_bundle("n2", comments=["b1", "b2"])),
        ]
        singles = [
            _single("n1", status="success", comments_used=3),
            _single("n2", status="success", comments_used=2),
        ]
        stats = compute_scope_comment_stats(works, singles)
        block = build_materials_block(works, singles)
        listed = [ln for ln in block.splitlines() if ln.startswith("- ")]
        assert stats["comments_shown"] == len(listed) == 5

    def test_scope_shown_respects_truncation_cap(self):
        """单篇超过 12 条 → 按 `_MAX_COMMENTS_SHOWN` 截断。"""
        works = [
            bundle_to_work(_bundle("n1", comments=["c%d" % i for i in range(30)]))
        ]
        singles = [_single("n1", status="success", comments_used=30)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_shown"] == 12

    def test_scope_shown_skips_blank_comments(self):
        """空白评论不计入（与材料块过滤一致）。"""
        works = [
            bundle_to_work(
                _bundle("n1", comments=["   ", "真实评论", "", "\t\n"])
            )
        ]
        singles = [_single("n1", status="success", comments_used=1)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_shown"] == 1

    def test_scope_stats_dedup_duplicate_note_ids(self):
        """重复 note_id 只计一次。"""
        b = _bundle("n1", comments=["c1", "c2"])
        works = [bundle_to_work(b), bundle_to_work(b)]
        singles = [_single("n1", status="success", comments_used=2)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_shown"] == 2
        assert stats["comments_analyzed_lower_bound"] == 2

    def test_scope_distinct_from_available(self):
        """下界 / 展示数 / 可用总量三者不得混淆。"""
        works = [bundle_to_work(_bundle("n1", comments=["c%d" % i for i in range(20)]))]
        singles = [_single("n1", status="success", comments_used=8)]
        stats = compute_scope_comment_stats(works, singles)
        assert stats["comments_analyzed_lower_bound"] == 8
        assert stats["comments_shown"] == 12
        assert len(works[0].comments) == 20  # available 与前两者都不同


class TestS3BCrossSideDuplicate:
    """修正 4 · 正反证据跨列表重复（两侧都保留）"""

    def test_same_excerpt_both_sides_both_kept(self):
        """同一摘录同时在两侧 → **两侧都保留**（不静默删除反例）。"""
        supports = [_eref("n1", "同一摘录", eid="ev_x")]
        counters = [_eref("n1", "同一摘录", eid="ev_x")]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f])
        r = out[0]
        assert len(r.supporting_evidence) == 1
        assert len(r.counter_evidence) == 1
        assert len(r.evidence) == 2  # 合并列表含两次

    def test_evidence_count_dedup_across_sides(self):
        """`evidence_count` 按去重后计，不重复计数。"""
        supports = [_eref("n1", "同一摘录", eid="ev_x")]
        counters = [_eref("n1", "同一摘录", eid="ev_x")]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f])
        assert out[0].evidence_count == 1

    def test_merged_list_equals_sum_of_sides(self):
        """合并列表长度 == 两侧长度之和。"""
        supports = [_eref("n1", "同", eid="ev_x")]
        counters = [_eref("n1", "同", eid="ev_x")]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f])
        r = out[0]
        assert len(r.evidence) == len(r.supporting_evidence) + len(r.counter_evidence)


class TestS3BTierVsDisplayCount:
    """修正 2 · 档位判定与展示数量区分"""

    def test_tier_uses_full_validated_supporting_count(self):
        """档位判定用**完整通过校验**的支持证据数（不被映射层二次裁剪影响）。"""
        supports = [
            _eref("n%d" % i, "摘录%d" % i, eid="ev_s%d" % i) for i in range(1, 5)
        ]
        f = _validated(supporting=supports, note_ids=["n1", "n2", "n3", "n4"])
        out = map_to_research_findings([f])
        # 4 篇支持 → medium（未达 strong 阈值：需 ≥4 篇 **且** ≥8 条）
        assert out[0].confidence_phrase == "证据有限"

    def test_supporting_evidence_count_is_display_count(self):
        """`supporting_evidence_count` == 交付展示的支持证据条数。"""
        supports = [
            _eref("n%d" % i, "摘录%d" % i, eid="ev_s%d" % i) for i in range(1, 4)
        ]
        f = _validated(supporting=supports)
        out = map_to_research_findings([f])
        assert out[0].supporting_evidence_count == len(out[0].supporting_evidence)

    def test_tier_thresholds_unchanged(self):
        """`_evidence_tier` 规则与阈值未被修改（strong 仍需 ≥4 篇且 ≥8 条）。"""
        from app.services.research.research_synthesis import _evidence_tier

        assert _evidence_tier(
            supporting_note_count=4, supporting_evidence_count=8, has_counter=False
        ) == "strong"
        assert _evidence_tier(
            supporting_note_count=4, supporting_evidence_count=7, has_counter=False
        ) == "medium"
        assert _evidence_tier(
            supporting_note_count=1, supporting_evidence_count=9, has_counter=False
        ) == "weak"


class TestS3BSummaryTwoStates:
    """修正 5 · summary 两态"""

    def test_empty_summary_fallback_and_degraded(self):
        """空白 summary → 提示文本 + degraded 记录。"""
        r = build_research_topics_result(
            findings=[],
            summary="",
            notes_used=1,
            created_at="2026-11-25T12:00:00",
        )
        assert r.summary.strip() != ""
        assert any("summary_missing" in d for d in r.degraded)

    def test_whitespace_summary_treated_as_empty(self):
        """纯空白等同空。"""
        r = build_research_topics_result(
            findings=[],
            summary="   \t\n  ",
            notes_used=1,
            created_at="2026-11-25T12:00:00",
        )
        assert any("summary_missing" in d for d in r.degraded)

    def test_normal_summary_preserved_verbatim(self):
        """正常 summary 原样保留（不裁剪、不改写）。"""
        text = "本轮材料中出现了几类不同的讨论方向。"
        r = build_research_topics_result(
            findings=[],
            summary=text,
            notes_used=1,
            created_at="2026-11-25T12:00:00",
        )
        assert r.summary == text
        assert not any("summary_missing" in d for d in r.degraded)

    def test_degraded_preserved_when_summary_ok(self):
        """已有 degraded 不被覆盖。"""
        r = build_research_topics_result(
            findings=[],
            summary="正常总结",
            degraded=["snapshot_reuse_failed"],
            notes_used=1,
            created_at="2026-11-25T12:00:00",
        )
        assert "snapshot_reuse_failed" in r.degraded


class TestS3BTraceabilityAndD1Constraints:
    """修正 1 / D1 · 追溯能力边界与契约约束"""

    def test_scope_attribution_flags_still_false(self):
        """三个能力边界常量仍为 false。"""
        r = build_research_topics_result(
            findings=[],
            summary="总结",
            notes_used=1,
            created_at="2026-11-25T12:00:00",
        )
        assert r.scope.evidence_attribution_verified is False
        assert r.scope.evidence_id_dedup_available is False
        assert r.scope.comment_id_available is False

    def test_evidence_ref_has_no_role_field(self):
        """未给 `ResearchEvidenceRef` 加 `role`（D1 方案 A 约束）。"""
        from app.models.schemas import ResearchEvidenceRef

        assert "role" not in ResearchEvidenceRef.model_fields

    def test_scope_new_fields_passed_through(self):
        """组装层把两个范围统计透传到 scope。"""
        r = build_research_topics_result(
            findings=[],
            summary="总结",
            notes_used=2,
            comments_analyzed_lower_bound=8,
            comments_shown=12,
            created_at="2026-11-25T12:00:00",
        )
        assert r.scope.comments_analyzed_lower_bound == 8
        assert r.scope.comments_shown == 12


class TestS3BLegacyCompatibility:
    """验收不变量 7 · 旧数据缺新增字段仍可读"""

    def test_legacy_result_loads_without_new_fields(self):
        """旧 JSON（无新增字段）可正常反序列化。"""
        legacy = {
            "summary": "旧结果",
            "findings": [
                {
                    "finding_id": "rf_01",
                    "title": "旧标题",
                    "finding": "旧正文",
                    "why": "旧理由",
                    "evidence": [],
                    "note_count": 0,
                    "evidence_count": 0,
                    "comment_evidence_count": 0,
                    "confidence_phrase": "证据有限",
                    "limitations": "",
                    "next_actions": [],
                    "evidence_strength": "weak",
                    "scope_hint": "",
                }
            ],
            "scope": {
                "keywords": [],
                "total_candidates": 0,
                "notes_used": 1,
                "comments_analyzed": 0,
                "comments_reused": 0,
                "sampling": "engagement_order",
                "evidence_attribution_verified": False,
                "evidence_id_dedup_available": False,
                "comment_id_available": False,
            },
            "limitations": [],
            "degraded": [],
            "note_ids_used": [],
            "claims_coverage_state": "not_attempted",
            "claims_coverage_summary": {},
            "created_at": "2026-11-20T10:00:00",
        }
        r = ResearchTopicsResult.model_validate(legacy)
        assert r.summary == "旧结果"
        # 新字段缺省
        assert r.findings[0].kind is None
        assert r.findings[0].supporting_evidence == []
        assert r.findings[0].counter_evidence == []
        assert r.findings[0].supporting_evidence_count == 0
        assert r.findings[0].supporting_note_count == 0
        # scope 新字段缺省为 None（**不是 0**）
        assert r.scope.comments_analyzed_lower_bound is None
        assert r.scope.comments_shown is None


class TestS3BTruncationConsistency:
    """验收不变量 8 · 裁剪一致性"""

    def test_truncation_keeps_merged_consistency(self):
        """超过 max_evidence 时恒等式仍成立。"""
        supports = [
            _eref("n1", "支持%d" % i, eid="ev_s%d" % i) for i in range(10)
        ]
        counters = [
            _eref("n2", "反例%d" % i, eid="ev_c%d" % i) for i in range(10)
        ]
        f = _validated(supporting=supports, counter=counters)
        out = map_to_research_findings([f], max_evidence_per_finding=5)
        r = out[0]
        assert len(r.evidence) <= 5
        assert len(r.evidence) == len(r.supporting_evidence) + len(r.counter_evidence)
        assert r.evidence_count == len(r.evidence)


class TestS3BNoCreationAdviceConflict:
    """验收不变量 6 · 不出现「证据有限 + 无条件建议创作」"""

    def test_no_conflict_limited_evidence_and_creation_advice(self):
        """证据有限时不得出现无条件「可基于此方向进入创作」。"""
        supports = [
            _eref("n%d" % i, "摘录%d" % i, eid="ev_s%d" % i) for i in range(1, 5)
        ]
        f = _validated(supporting=supports, note_ids=["n1", "n2", "n3", "n4"])
        out = map_to_research_findings([f])
        r = out[0]
        assert r.confidence_phrase != "证据相对充分"
        assert not any(a == "可基于此方向进入创作" for a in r.next_actions)
