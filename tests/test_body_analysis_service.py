"""正文语义分析服务测试。

重点：
1. 四类 claim 分类与逐条证据核验（定位失败即丢弃）。
2. `body_segmented` 与 `body_truncated` 语义严格区分。
3. 失败时 `degraded` 非空，**不产生**内容材料（不静默退回截断正文）。
4. 评论不得混入正文分析。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.services.body_analysis_service as svc  # noqa: E402
from app.models.schemas import (  # noqa: E402
    BodyClaim,
    BodyEvidence,
    BodyStructure,
    NoteBodyAnalysis,
)


def _patch_invoke(monkeypatch, out: Any, calls: List[Dict[str, Any]] = None):
    """替换 LLM 调用链。"""
    def _fake(body, *, note_id, title, body_chars, segment_note):
        if calls is not None:
            calls.append({"body": body, "body_chars": body_chars})
        return out

    monkeypatch.setattr(svc, "_invoke_chain", _fake)


def _llm_out(claims=None, structure=None) -> Any:
    return svc._BodyAnalysisLLMOut(
        claims=claims or [],
        structure=structure or {},
    )


# ── 证据核验 ────────────────────────────────────────────────────────────────

def test_claim_with_locatable_evidence_kept(monkeypatch):
    body = "作者认为虚拟歌手不侵权，这是他的个人判断。"
    _patch_invoke(monkeypatch, _llm_out(claims=[{
        "claim_type": "opinion",
        "text": "作者认为虚拟歌手不侵权",
        "is_core_claim": True,
        "evidence": [{"excerpt": "虚拟歌手不侵权"}],
    }]))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert len(r.claims) == 1
    c = r.claims[0]
    assert c.claim_type == "opinion"
    assert c.is_core_claim is True
    assert c.evidence and c.evidence[0].verified is True
    # 语义边界
    assert c.verification == "third_party_unverified"
    assert c.support_status == "unassessed"


def test_claim_with_unlocatable_evidence_dropped(monkeypatch):
    body = "作者认为虚拟歌手不侵权。"
    _patch_invoke(monkeypatch, _llm_out(claims=[
        {"claim_type": "opinion", "text": "有证据的说法", "evidence": [{"excerpt": "虚拟歌手不侵权"}]},
        {"claim_type": "content", "text": "无证据的说法", "evidence": [{"excerpt": "完全不存在"}]},
    ]))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert len(r.claims) == 1
    assert r.claims[0].text == "有证据的说法"
    assert "dropped_unverified_claims:1" in r.degraded


def test_claim_without_evidence_dropped(monkeypatch):
    body = "作者认为虚拟歌手不侵权。"
    _patch_invoke(monkeypatch, _llm_out(claims=[
        {"claim_type": "opinion", "text": "没有任何证据", "evidence": []},
    ]))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert r.claims == []
    assert "no_verified_evidence" in r.degraded


def test_invalid_claim_type_normalized(monkeypatch):
    body = "作者认为虚拟歌手不侵权。"
    _patch_invoke(monkeypatch, _llm_out(claims=[{
        "claim_type": "不存在的类型",
        "text": "作者认为虚拟歌手不侵权",
        "evidence": [{"excerpt": "虚拟歌手不侵权"}],
    }]))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert r.claims[0].claim_type == "content"


def test_structure_independent_from_claims(monkeypatch):
    body = "开篇先说结论。第二段展开论证。"
    _patch_invoke(monkeypatch, _llm_out(
        claims=[{
            "claim_type": "opinion",
            "text": "作者先说结论",
            "evidence": [{"excerpt": "开篇先说结论"}],
        }],
        structure={
            "opening_approach": "结论先行",
            "narrative_structure": "结论后展开",
            "expression_style": "平实",
            "closing_approach": "无明显引导",
            "content_type": "opinion",
            "structure_evidence": [{"excerpt": "开篇先说结论"}],
        },
    ))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert r.structure.opening_approach == "结论先行"
    assert r.structure.structure_valid is True
    assert r.structure.structure_evidence[0].verified is True
    # 结构不在 claims 里
    assert all(c.claim_type != "structure" for c in r.claims)


# ── body_segmented vs body_truncated ───────────────────────────────────────

def test_short_body_not_segmented_not_truncated(monkeypatch):
    body = "这是一段足够长的正文内容"
    _patch_invoke(monkeypatch, _llm_out(claims=[]))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert r.body_segmented is False
    assert r.body_truncated is False
    assert r.body_chars == len(body)


def test_body_under_min_length_marks_no_body(monkeypatch):
    """正文过短（< 8 字）视为无正文，明确降级。"""
    _patch_invoke(monkeypatch, _llm_out(claims=[]))
    r = svc.analyze_body_text(note_id="n1", title="t", body="短")
    assert r.degraded == ["no_body"]
    assert r.body_chars == 0


def test_segmented_all_success_is_not_truncated(monkeypatch):
    """分段处理但全部成功 → segmented=True，truncated=False（没丢失）。"""
    body = "A" * 2000 + "\n\n" + "B" * 2000
    calls: List[Dict[str, Any]] = []
    _patch_invoke(monkeypatch, _llm_out(claims=[]), calls)
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert len(calls) >= 2, "长正文应被分段"
    assert r.body_segmented is True
    assert r.body_truncated is False, "分段成功不等于截断"
    assert r.coverage_ratio == 1.0


def test_segmented_with_failure_is_truncated(monkeypatch):
    """某段失败 → 确有正文未进入分析 → truncated=True。"""
    body = "A" * 2000 + "\n\n" + "B" * 2000
    state = {"n": 0}

    def _fake(body_seg, *, note_id, title, body_chars, segment_note):
        state["n"] += 1
        if state["n"] == 2:
            raise RuntimeError("boom")
        return _llm_out(claims=[])

    monkeypatch.setattr(svc, "_invoke_chain", _fake)
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert r.body_segmented is True
    assert r.body_truncated is True
    assert r.coverage_ratio < 1.0
    assert any("body_segmented_partial_fail" in d for d in r.degraded)


def test_coverage_ratio_uses_actual_chars(monkeypatch):
    body = "A" * 100
    _patch_invoke(monkeypatch, _llm_out(claims=[]))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert r.body_total_chars == 100
    assert r.body_chars == 100
    assert r.coverage_ratio == 1.0


# ── 失败路径 ────────────────────────────────────────────────────────────────

def test_empty_body_marks_no_body(monkeypatch):
    _patch_invoke(monkeypatch, _llm_out(claims=[]))
    r = svc.analyze_body_text(note_id="n1", title="t", body="")
    assert r.degraded == ["no_body"]
    assert r.has_valid_result is False


def test_llm_exception_degrades(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("llm down")

    monkeypatch.setattr(svc, "_invoke_chain", _boom)
    r = svc.analyze_body_text(note_id="n1", title="t", body="一段足够长的正文内容用于测试。")
    assert r.degraded
    assert r.has_valid_result is False


def test_has_valid_result_requires_evidence(monkeypatch):
    body = "作者认为虚拟歌手不侵权。"
    _patch_invoke(monkeypatch, _llm_out(claims=[{
        "claim_type": "opinion",
        "text": "作者认为虚拟歌手不侵权",
        "evidence": [{"excerpt": "虚拟歌手不侵权"}],
    }]))
    r = svc.analyze_body_text(note_id="n1", title="t", body=body)
    assert r.has_valid_result is True


# ── 评论隔离 ────────────────────────────────────────────────────────────────

def test_analyze_bundle_body_only_reads_raw_content(monkeypatch):
    """analyze_bundle_body 只取 raw_content，不读 comments。"""
    captured = {}

    def _fake(body, *, note_id, title, body_chars, segment_note):
        captured["body"] = body
        return _llm_out(claims=[])

    monkeypatch.setattr(svc, "_invoke_chain", _fake)

    class FakeBundle:
        note_id = "n1"
        title = "标题"
        raw_content = "只读正文的测试内容，足够长。"
        comments_raw = ["评论内容不应该出现在这里"]
        comment_snapshot = {"discussion_topic": "不该被读"}

    svc.analyze_bundle_body(FakeBundle())
    assert captured["body"] == "只读正文的测试内容，足够长。"
    assert "评论" not in captured["body"]
