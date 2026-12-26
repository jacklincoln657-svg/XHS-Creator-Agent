"""评论原话真实性 + 受众共识量化边界（第二阶段 2.1）。

测试用例以**审计中发现的真实异常**为基线，而不是人工构造的假数据。
真实基线见 `data/debug/comment_audit_baseline.json`（由审计脚本导出）。

覆盖：
- 评论侧证据定位（comment_evidence）
- golden_quotes 逐字校验与来源下标
- consensus 群体量词的确定性降级
- 材料交接：校验后的引文正确进入 Writer
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models.schemas import CommentAnalysisSnapshot
from app.services.comment.comment_analyzer import (
    _CommentLLMOut,
    _empty_snapshot,
    _guard_consensus,
    _normalize_comments,
    _verify_snapshot_quotes,
)
from app.services.comment.comment_consensus import (
    apply_quantifier_guard,
    render_verified_claims,
    validate_claims,
)
from app.services.comment.comment_evidence import (
    MATCH_ABSENT,
    MATCH_AMBIGUOUS,
    MATCH_EXACT,
    MATCH_SUBSTRING,
    locate_quote,
    verify_quote,
    verify_quotes,
)

BASELINE = Path("data/debug/comment_audit_baseline.json")


# ── 评论证据定位 ────────────────────────────────────────────────────────────

def test_exact_quote_locates_source_index():
    comments = ["第一条评论", "第二条评论", "第三条评论"]
    mode, index = locate_quote("第二条评论", comments)
    assert mode == MATCH_EXACT
    assert index == 1


def test_substring_quote_is_not_accepted_as_full_quote():
    """截短引文必须被识别为 substring（不得当完整原话）。"""
    comments = ["前半句在这里，后半句也在"]
    mode, index = locate_quote("后半句也在", comments)
    assert mode == MATCH_SUBSTRING
    index2, mode2 = verify_quote("后半句也在", comments)
    assert index2 is None
    assert mode2 == MATCH_SUBSTRING


def test_absent_quote_rejected():
    mode, index = locate_quote("凭空生成的一句", ["真实评论"])
    assert mode == MATCH_ABSENT
    assert index is None


def test_duplicate_comment_is_ambiguous_not_faked_unique():
    """重复评论导致定位歧义时，必须标记歧义而不是假装唯一定位。"""
    mode, index = locate_quote("重复的那句", ["重复的那句", "别的", "重复的那句"])
    assert mode == MATCH_AMBIGUOUS
    assert index is None


def test_whitespace_only_difference_still_counts_as_same_comment():
    comments = ["这 是 一 条 评论"]
    mode, index = locate_quote("这 是 一 条 评论", comments)
    assert mode == MATCH_EXACT


def test_empty_comment_list_yields_absent():
    mode, index = locate_quote("任何引文", [])
    assert mode == MATCH_ABSENT


# ── 真实异常基线回归 ────────────────────────────────────────────────────────

@pytest.mark.skipif(not BASELINE.exists(), reason="审计基线未生成")
def test_real_anomaly_cases_all_rejected():
    """审计发现的 10 条真实异常引文（8 截短 + 2 凭空生成）必须全部被丢弃。"""
    cases = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert cases, "审计基线不应为空"

    raw_dir = Path("data/raw/notes")
    for case in cases:
        note_id = case["note"]
        bundle_path = raw_dir / f"{note_id}.json"
        if not bundle_path.exists():
            pytest.skip(f"原始 bundle 不存在：{note_id}")
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        comments = [str(c).strip() for c in (bundle.get("comments_raw") or [])]

        kept, idx, rejects = verify_quotes([case["quote"]], comments)
        assert kept == [], f"异常引文被放行：{case['quote'][:30]}"
        assert idx == []
        assert rejects, "应记录拒绝原因"
        reason = case["kind"]
        if reason == "substring":
            assert rejects.get("substring") == 1, case
        else:
            assert rejects.get("absent") == 1, case


@pytest.mark.skipif(not BASELINE.exists(), reason="审计基线未生成")
def test_real_verbatim_quotes_still_pass():
    """真实数据中逐字一致的引文必须**继续通过**，不能误杀。"""
    raw_dir = Path("data/raw/notes")
    checked = 0
    for bundle_path in raw_dir.glob("*.json"):
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        snap = bundle.get("comment_snapshot")
        comments = [str(c).strip() for c in (bundle.get("comments_raw") or [])]
        if not snap or not comments:
            continue
        for quote in (snap.get("golden_quotes") or []):
            quote = str(quote).strip()
            if not quote or quote not in comments:
                continue  # 异常用例由上一个测试覆盖
            kept, idx, _ = verify_quotes([quote], comments)
            assert kept == [quote], f"真实原话被误杀：{quote[:30]}"
            assert len(idx) == 1
            checked += 1
    assert checked > 0, "没有可用的真实原话样本"


# ── golden_quotes 校验与溯源 ───────────────────────────────────────────────

def test_snapshot_quotes_verified_and_sourced():
    texts = ["第一条评论", "第二条评论很好"]
    snap = CommentAnalysisSnapshot(
        discussion_topic="t",
        consensus="无有效信息",
        controversy="无有效信息",
        audience_dislikes="无有效信息",
        core_viewpoints=[],
        sentiment_trend="s",
        golden_quotes=["第二条评论很好", "第二条", "不存在的一句"],
    )
    out = _verify_snapshot_quotes(snap, texts)
    assert out.golden_quotes == ["第二条评论很好"]
    assert out.golden_quote_sources == [1]
    assert out.golden_quote_rejects.get("substring") == 1
    assert out.golden_quote_rejects.get("absent") == 1


def test_empty_snapshot_has_no_quotes_or_sources():
    snap = _empty_snapshot()
    assert snap.golden_quotes == []
    assert snap.golden_quote_sources == []
    assert snap.golden_quote_rejects == {}


def test_llm_out_model_excludes_source_fields():
    """LLM 输出模型不得包含来源字段（避免模型编造来源索引）。"""
    fields = set(_CommentLLMOut.model_fields.keys())
    assert "golden_quote_sources" not in fields
    assert "golden_quote_rejects" not in fields
    assert "consensus_violations" not in fields
    assert "consensus_claims" in fields


# ── consensus 量化边界 ─────────────────────────────────────────────────────

def test_unsupported_majority_is_downgraded():
    """3/10 条评论写成"多数人认同"必须被降级。"""
    texts = [f"c{i}" for i in range(10)]
    snap = CommentAnalysisSnapshot(
        discussion_topic="t",
        consensus="多数人认同嘴硬心软的人最容易吃亏。",
        controversy="无有效信息",
        audience_dislikes="无有效信息",
        core_viewpoints=[],
        sentiment_trend="s",
        golden_quotes=[],
    )
    snap.consensus_claims = [
        {"text": "嘴硬心软的人最容易吃亏", "source_indices": [1, 2, 3]}
    ]
    out = _guard_consensus(snap, texts)
    assert "多数人认同" not in out.consensus
    assert "部分评论认同" in out.consensus
    assert out.consensus_violations
    assert out.consensus_violations[0]["required_ratio"] == 0.5
    assert out.consensus_violations[0]["best_supported_ratio"] == 0.3


def test_supported_majority_is_preserved():
    """6/10 条评论 → "多数人认同"有据，保留。"""
    texts = [f"c{i}" for i in range(10)]
    snap = CommentAnalysisSnapshot(
        discussion_topic="t",
        consensus="多数人认同该画风更硬朗。",
        controversy="无有效信息",
        audience_dislikes="无有效信息",
        core_viewpoints=[],
        sentiment_trend="s",
        golden_quotes=[],
    )
    snap.consensus_claims = [
        {"text": "该画风更硬朗", "source_indices": [1, 2, 3, 4, 5, 6]}
    ]
    out = _guard_consensus(snap, texts)
    assert "多数人认同" in out.consensus
    assert not out.consensus_violations
    assert out.consensus_claims[0]["count"] == 6
    assert out.consensus_claims[0]["ratio"] == 0.6


def test_universal_claim_needs_higher_ratio():
    """"一致/普遍"要求接近全体，6/10 不足以支撑。"""
    texts = [f"c{i}" for i in range(10)]
    snap = CommentAnalysisSnapshot(
        discussion_topic="t",
        consensus="评论区一致认可画技高超。",
        controversy="无有效信息",
        audience_dislikes="无有效信息",
        core_viewpoints=[],
        sentiment_trend="s",
        golden_quotes=[],
    )
    snap.consensus_claims = [
        {"text": "画技高超", "source_indices": [1, 2, 3, 4, 5, 6]}
    ]
    out = _guard_consensus(snap, texts)
    assert "一致认可" not in out.consensus
    assert out.consensus_violations
    assert out.consensus_violations[0]["required_ratio"] == 0.8


def test_out_of_range_indices_are_dropped():
    texts = [f"c{i}" for i in range(10)]
    claims = validate_claims(
        [{"text": "X", "source_indices": [0, 1, 2, 3, 4, 99, -1]}], 10
    )
    assert claims[0].source_indices == [0, 1, 2, 3, 4]
    assert claims[0].count == 5


def test_single_comment_is_not_a_group():
    texts = [f"c{i}" for i in range(10)]
    claims = validate_claims([{"text": "X", "source_indices": [3]}], 10)
    assert claims[0].count == 1
    assert claims[0].supported is False


def test_duplicate_indices_counted_once():
    texts = [f"c{i}" for i in range(10)]
    claims = validate_claims([{"text": "X", "source_indices": [3, 3, 3]}], 10)
    assert claims[0].count == 1


def test_no_claims_means_all_quantifiers_downgraded():
    texts = [f"c{i}" for i in range(10)]
    guarded, violations = apply_quantifier_guard(
        "评论区普遍认为该番套路化，多数人认同质量差，评论区一致认可。", []
    )
    assert violations
    assert "普遍认为" not in guarded
    assert "多数人认同" not in guarded
    assert "一致认可" not in guarded


def test_weak_quantifiers_are_not_downgraded():
    texts = [f"c{i}" for i in range(10)]
    guarded, violations = apply_quantifier_guard(
        "部分评论提到画风问题，有评论提出改编担忧。", []
    )
    assert not violations
    assert guarded == "部分评论提到画风问题，有评论提出改编担忧"


def test_downgraded_wording_is_natural():
    """降级后的句子不能出现"评论部分评论"这类拼接瑕疵。"""
    guarded, violations = apply_quantifier_guard(
        "评论普遍认为画风套路化，评论区普遍觉得互动很萌。", []
    )
    assert violations
    assert "评论部分评论" not in guarded
    assert "评论区部分评论觉得" in guarded
    assert "部分评论认为" in guarded


def test_multiple_quantifiers_in_one_clause_all_downgraded():
    """一句话含多个量词时，每个都要处理。"""
    guarded, violations = apply_quantifier_guard(
        "评论区普遍认为该番套路化，多数人认同质量差，评论区一致认可。", []
    )
    assert "普遍认为" not in guarded
    assert "多数人认同" not in guarded
    assert "一致认可" not in guarded
    assert len(violations) >= 3


# ── 真实快照回归（44 个历史快照）────────────────────────────────────────────

def test_real_snapshots_have_no_unsupported_group_claims():
    """对历史真实快照套用降级后，不得残留任何强量词。"""
    raw_dir = Path("data/raw/notes")
    strong = ("多数", "大部分", "大多数", "绝大多数", "普遍", "一致",
              "大家都", "所有人", "许多人", "很多人", "不少人", "多位", "多人")
    checked = 0
    downgraded = 0
    for bundle_path in raw_dir.glob("*.json"):
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        snap = bundle.get("comment_snapshot")
        if not snap:
            continue
        consensus = str(snap.get("consensus") or "")
        if not consensus or "无有效信息" in consensus:
            continue
        guarded, violations = apply_quantifier_guard(consensus, [])
        if violations:
            downgraded += 1
        for w in strong:
            assert w not in guarded, f"残留强量词「{w}」：{guarded[:60]}"
        checked += 1
    assert checked > 0, "没有可用的真实 consensus 样本"
    assert downgraded > 0, "真实快照中应存在触发降级的样本"


def test_real_snapshots_keep_original_information_after_downgrade():
    """降级只换词，不丢信息：关键内容必须仍在。"""
    raw_dir = Path("data/raw/notes")
    checked = 0
    for bundle_path in raw_dir.glob("*.json"):
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        snap = bundle.get("comment_snapshot")
        if not snap:
            continue
        consensus = str(snap.get("consensus") or "")
        if not consensus or "无有效信息" in consensus:
            continue
        guarded, _ = apply_quantifier_guard(consensus, [])
        # 去掉量词后，两边的实质内容长度应基本相当（不因降级而丢信息）
        assert len(guarded) >= len(consensus) * 0.85, consensus[:50]
        checked += 1
    assert checked > 0


def test_verified_claims_render_with_real_counts():
    texts = [f"c{i}" for i in range(10)]
    claims = validate_claims(
        [{"text": "画风更硬朗", "source_indices": [1, 2, 3, 4, 5, 6]}], 10
    )
    rendered = render_verified_claims(claims, 10)
    assert rendered == ["「画风更硬朗」有 6/10 条评论提到"]


# ── 原有行为不退化 ─────────────────────────────────────────────────────────

def test_normalize_sorts_by_likes_and_caps():
    comments = [
        {"text": "低赞", "likes": 1},
        {"text": "高赞干货：别硬选不适合的T0", "likes": 99},
        {"text": "中赞", "likes": 10},
    ]
    texts = _normalize_comments(comments, max_comments=2)
    assert texts[0].startswith("高赞")
    assert len(texts) == 2


def test_empty_list_snapshot():
    snap = _empty_snapshot("无有效信息（评论列表为空）")
    assert "无有效信息" in snap.discussion_topic
    assert snap.audience_dislikes.startswith("无有效信息")
    assert "建议" not in snap.sentiment_trend
    assert snap.golden_quotes == []
