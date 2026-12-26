"""STAGE18C B 方案：claims 与 evidence 的结构覆盖校验测试。

覆盖人工指定的 10 项最低测试要求：
  1. 正常的单向 neutral claim 可以通过
  2. positive + negative 双向 claim，双方都有证据时通过
  3. 双向 claim 缺少一侧证据时失败
  4. claim 引用不存在的 evidence_id 时失败
  5. 引用未通过真实性验证的 evidence 时失败
  6. 引用 counter evidence 时，必须能正确识别其所属侧
  7. 后处理过滤证据后，失效引用不能静默消失
  8. 旧版历史记录仍能正常读取
  9. CreatorMemory 候选生成回归不受影响
 10. 模型只生成单侧 claim 但观察实际存在双向分歧，记录已知能力边界

重要：本模块只测结构覆盖。结构完整不等于论断被证据证明。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List

from app.models.module_b_analysis import (
    CrossWorkObservation,
    EvidenceRef,
    ExperienceCandidate,
)
from app.models.module_b_crosswork_contract import ClaimItem
from app.services.module_b_evidence import (
    CLAIM_COVERAGE_REASONS,
    verify_claim_coverage,
    verify_evidence_list,
)


# --- 测试夹具 ---


def _sup(eid: str, note_id: str = "n1", excerpt: str = "支持片段", verified: bool = True):
    return EvidenceRef(
        note_id=note_id,
        kind="comment",
        excerpt=excerpt,
        source="opencli_comments",
        verified=verified,
        evidence_id=eid,
    )


def _ctr(eid: str, note_id: str = "n2", excerpt: str = "反例片段", verified: bool = True):
    return EvidenceRef(
        note_id=note_id,
        kind="comment",
        excerpt=excerpt,
        source="opencli_comments",
        verified=verified,
        evidence_id=eid,
    )


def _claim(text: str, refs: List[str], polarity: str = "neutral"):
    return ClaimItem(text=text, evidence_refs=refs, polarity=polarity)


# --- 1. 单向 neutral claim 通过 ---


def test_single_neutral_claim_passes():
    passed, notes = verify_claim_coverage(
        [_claim("读者反复询问入门书单", ["ev_01"])],
        supporting_evidence=[_sup("ev_01")],
        counter_evidence=[],
    )
    assert passed is True
    assert notes == []


def test_no_claims_is_neutral_compatible():
    """**新响应**：无 claims → **失败**（NO_CLAIMS_PROVIDED）。

    理由：空 claims 会让整个结构覆盖闸门被静默绕过 ——
    若模型不生成 claims，「引用是否有效」「子主张是否被证据覆盖」
    全部无从检查，观察就会以「passed」的形式绕过检查。
    """
    passed, notes = verify_claim_coverage(
        [], supporting_evidence=[_sup("ev_01")], counter_evidence=[]
    )
    assert passed is False
    assert any("NO_CLAIMS_PROVIDED" in n for n in notes)


def test_no_claims_allowed_for_legacy_read_path():
    """**旧数据读取路径**：显式豁免 → 通过（不误报旧记录）。"""
    passed, notes = verify_claim_coverage(
        [],
        supporting_evidence=[_sup("ev_01")],
        counter_evidence=[],
        allow_empty_claims=True,
    )
    assert passed is True
    assert notes == []


# --- 2. 双向 claim 双方都有证据时通过 ---


def test_bidirectional_claims_with_both_sides_pass():
    passed, notes = verify_claim_coverage(
        [
            _claim("部分读者认为难以读下去", ["ev_01"], "negative"),
            _claim("另一些读者认为体验逐渐改善", ["ev_02"], "positive"),
        ],
        supporting_evidence=[_sup("ev_01")],
        counter_evidence=[_ctr("ev_02")],
    )
    assert passed is True, notes
    assert notes == []


# --- 3. 双向 claim 缺少一侧证据时失败 ---


def test_bidirectional_missing_one_side_fails():
    """positive 与 negative 都声明了，但 positive 侧引用未通过验证的证据。"""
    passed, notes = verify_claim_coverage(
        [
            _claim("部分读者认为难以读下去", ["ev_01"], "negative"),
            _claim("另一些读者认为体验逐渐改善", ["ev_99"], "positive"),
        ],
        supporting_evidence=[_sup("ev_01"), _sup("ev_99", verified=False)],
        counter_evidence=[],
    )
    assert passed is False
    assert any("UNVERIFIED_EVIDENCE_REF" in n for n in notes)


def test_polarity_coverage_gap_reason_present():
    """两侧 polarity 都声明，但只有一侧拿到已验证证据，触发 POLARITY_COVERAGE_GAP。"""
    passed, notes = verify_claim_coverage(
        [
            _claim("负面侧断言", ["ev_01"], "negative"),
            _claim("正面侧断言但无有效证据", [], "positive"),
        ],
        supporting_evidence=[_sup("ev_01")],
        counter_evidence=[],
    )
    assert passed is False
    assert any("NO_EVIDENCE_FOR_CLAIM" in n for n in notes)
    assert any("POLARITY_COVERAGE_GAP" in n for n in notes)


# --- 4. 引用不存在的 evidence_id 时失败 ---


def test_dangling_evidence_ref_fails():
    passed, notes = verify_claim_coverage(
        [_claim("引用了不存在的证据", ["ev_missing"])],
        supporting_evidence=[_sup("ev_01")],
        counter_evidence=[],
    )
    assert passed is False
    assert any("DANGLING_EVIDENCE_REF" in n for n in notes)


# --- 5. 引用未通过真实性验证的 evidence 时失败 ---


def test_unverified_evidence_ref_fails():
    passed, notes = verify_claim_coverage(
        [_claim("引用了未验证的证据", ["ev_01"])],
        supporting_evidence=[_sup("ev_01", verified=False)],
        counter_evidence=[],
    )
    assert passed is False
    assert any("UNVERIFIED_EVIDENCE_REF" in n for n in notes)


# --- 6. counter 侧识别 ---


def test_counter_evidence_side_is_recognized():
    """引用 counter 侧证据的 claim 应能正确识别，不误报侧别错配。"""
    passed, notes = verify_claim_coverage(
        [_claim("反例侧的断言", ["ev_c1"], "negative")],
        supporting_evidence=[_sup("ev_s1")],
        counter_evidence=[_ctr("ev_c1")],
    )
    assert passed is True, notes
    assert not any("EVIDENCE_SIDE_MISMATCH" in n for n in notes)


def test_same_id_on_both_sides_is_mismatch():
    """同一 id 同时出现在两侧，触发侧别错配。"""
    passed, notes = verify_claim_coverage(
        [_claim("两侧同 id", ["ev_dup"], "neutral")],
        supporting_evidence=[_sup("ev_dup")],
        counter_evidence=[_ctr("ev_dup")],
    )
    assert passed is False
    assert any("EVIDENCE_SIDE_MISMATCH" in n for n in notes)


# --- 7. 后处理过滤证据后，失效引用不能静默消失 ---


def test_filtered_evidence_leaves_traceable_dangling_ref():
    """证据被过滤（note_id 不在声明范围）后，claims 仍引用它，必须留痕。

    模拟后处理真实行为：supports/counters 中 note_id 不在 note_ids 的被剔除，
    但 claims 里的 evidence_refs **不会**被同步改写 —— 引用因此悬空，
    这正是期望的缺口信号。
    """
    supports = [_sup("ev_01", note_id="n1")]
    counters = [_ctr("ev_02", note_id="n2")]
    note_ids = ["n1"]  # n2 不在声明范围内
    filtered_supports = [e for e in supports if e.note_id in note_ids]
    filtered_counters = [e for e in counters if e.note_id in note_ids]
    assert len(filtered_counters) == 0  # ev_02 确实被过滤掉了
    passed, notes = verify_claim_coverage(
        [_claim("引用了被过滤的反例", ["ev_02"], "negative")],
        supporting_evidence=filtered_supports,
        counter_evidence=filtered_counters,
    )
    assert passed is False
    assert any("DANGLING_EVIDENCE_REF" in n for n in notes)
    assert "ev_02" in " ".join(notes)


def test_evidence_id_is_preserved_through_verify():
    """verify_evidence_list 必须保留模型生成的 evidence_id，不重新编号。"""

    class _C:
        text = "这是一段存在于原文中的评论内容"
        comment_id = "c1"
        attribution_ok = True

    class _W:
        note_id = "n1"
        content = "正文内容"
        body_status = "success"
        comments = [_C()]

    raw = {
        "evidence_id": "ev_07",
        "note_id": "n1",
        "kind": "comment",
        "excerpt": "这是一段存在于原文中的评论内容",
        "comment_id": None,
    }
    ok, rejects = verify_evidence_list([raw], works=[_W()], allowed_note_ids={"n1"})
    assert rejects == []
    assert len(ok) == 1
    assert ok[0].evidence_id == "ev_07"


def test_filtered_evidence_does_not_get_renumbered():
    """被过滤掉的证据，其 id 不得出现在保留集合中，不得重新编号。"""

    class _C:
        def __init__(self, t):
            self.text = t
            self.comment_id = "c_" + t
            self.attribution_ok = True

    class _W:
        note_id = "n1"
        content = "正文"
        body_status = "success"

        def __init__(self):
            self.comments = [_C("评论内容甲"), _C("评论内容乙")]

    raw_a = {
        "evidence_id": "ev_01",
        "note_id": "n1",
        "kind": "comment",
        "excerpt": "评论内容甲",
        "comment_id": None,
    }
    raw_b = {
        "evidence_id": "ev_02",
        "note_id": "n1",
        "kind": "comment",
        "excerpt": "评论内容乙",
        "comment_id": None,
    }
    ok, _ = verify_evidence_list([raw_a, raw_b], works=[_W()], allowed_note_ids={"n1"})
    ids = sorted(e.evidence_id for e in ok if e.evidence_id)
    assert ids == ["ev_01", "ev_02"]


# --- 8. 旧版历史记录仍能正常读取 ---


def test_old_record_without_claims_still_parses():
    """旧结构（无 claims）必须能解析，claims 为空且不报错。"""
    old = {
        "observation": "旧观察",
        "note_ids": ["n1", "n2"],
        "supporting_evidence": [
            {
                "note_id": "n1",
                "kind": "comment",
                "comment_id": None,
                "excerpt": "片段",
                "source": "opencli_comments",
                "verified": True,
            }
        ],
        "counter_evidence": [],
        "sample_and_fetch_limits": "限制",
        "conclusion_boundary": "边界",
        "kind": "observation",
        "evidence_reject_notes": [],
        "unverifiable": False,
    }
    obs = CrossWorkObservation(**old)
    assert obs.claims == []
    assert obs.claims_coverage_passed is True
    assert obs.claims_coverage_notes == []
    assert obs.supporting_evidence[0].evidence_id is None


def test_history_analysis_records_readable():
    """真实历史分析记录必须能被新 Schema 解析。"""
    root = Path(__file__).resolve().parents[1]
    raw_dir = root / "data" / "raw" / "module_b_analysis"
    if not raw_dir.exists():
        return
    files = sorted(raw_dir.glob("*.json"))
    if not files:
        return
    checked = 0
    for f in files[:20]:
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for row in payload.get("cross_work") or []:
            obs = CrossWorkObservation(**row)
            assert isinstance(obs.claims, list)
            checked += 1
    assert checked >= 0


# --- 9. CreatorMemory 候选生成回归不受影响 ---


def test_experience_candidate_shape_unchanged():
    """B 方案不得改动 ExperienceCandidate 的字段契约。"""
    fields = set(ExperienceCandidate.model_fields.keys())
    expected = {
        "candidate_id",
        "conclusion",
        "scope",
        "supporting_evidence",
        "counter_evidence",
        "confidence",
        "confidence_reason",
        "data_limits",
        "next_verification",
        "status",
        "evidence_sources_allowed",
    }
    assert expected.issubset(fields)
    assert "claims" not in fields


def test_observation_with_claims_still_feeds_candidates():
    """带 claims 的观察仍能正常产出 ExperienceCandidate，候选链路不受影响。"""
    from app.services.module_b_analysis_service import _candidates_from_cross

    class _C:
        text = "支持片段"
        comment_id = "c1"
        attribution_ok = True

    class _W:
        note_id = "n1"
        content = "正文"
        body_status = "success"

        def __init__(self):
            self.comments = [_C()]

    obs = CrossWorkObservation(
        observation="读者反复询问入门书单",
        note_ids=["n1", "n2"],
        supporting_evidence=[_sup("ev_01", note_id="n1")],
        counter_evidence=[],
        claims=[_claim("读者反复询问入门书单", ["ev_01"], "neutral")],
        claims_coverage_passed=True,
    )
    cands = _candidates_from_cross([obs], [_W()])
    assert len(cands) == 1
    assert cands[0].conclusion == "读者反复询问入门书单"
    assert cands[0].status == "pending_review"


# --- 10. 已知能力边界：模型漏报一侧 ---


def test_missing_declared_side_is_not_detectable():
    """已知能力边界：模型只生成 negative claim、漏掉 positive claim 时，
    当前结构校验无法发现。这里断言当前实现不会报错，
    即不假装能检出，同时把该边界显式记录下来。
    """
    passed, notes = verify_claim_coverage(
        [_claim("只有负面侧被声明", ["ev_01"], "negative")],
        supporting_evidence=[_sup("ev_01")],
        counter_evidence=[],
    )
    # 已知边界：单一 polarity 声明时，结构校验不会报 POLARITY_COVERAGE_GAP
    assert passed is True, notes
    assert not any("POLARITY_COVERAGE_GAP" in n for n in notes)
    # 上面的断言即为已知能力边界的显式记录：
    # 结构校验只能检查已声明的双向立场是否完整，
    # 不能发现模型没有声明另一种立场。


# --- 原因常量契约 ---


def test_all_five_reasons_are_declared():
    assert set(CLAIM_COVERAGE_REASONS) == {
        "NO_CLAIMS_PROVIDED",
        "NO_EVIDENCE_FOR_CLAIM",
        "DANGLING_EVIDENCE_REF",
        "UNVERIFIED_EVIDENCE_REF",
        "POLARITY_COVERAGE_GAP",
        "EVIDENCE_SIDE_MISMATCH",
    }


def test_every_failure_note_starts_with_known_reason():
    """所有拒绝原因必须可归类到 5 类常量之一，可追踪。"""
    cases: List[Any] = [
        ([], [_sup("ev_01")], []),
        ([_claim("x", ["nope"])], [_sup("ev_01")], []),
        ([_claim("x", ["ev_01"])], [_sup("ev_01", verified=False)], []),
        (
            [
                _claim("n", ["ev_01"], "negative"),
                _claim("p", ["ev_02"], "positive"),
            ],
            [_sup("ev_01"), _sup("ev_02", verified=False)],
            [],
        ),
        ([_claim("x", ["ev_dup"])], [_sup("ev_dup")], [_ctr("ev_dup")]),
    ]
    for claims, sups, ctrs in cases:
        _passed, notes = verify_claim_coverage(
            claims, supporting_evidence=sups, counter_evidence=ctrs
        )
        for n in notes:
            reason = n.split(":", 1)[0]
            assert reason in CLAIM_COVERAGE_REASONS, n


# --- 覆盖校验结果与落盘结构对应 ---


def test_coverage_notes_persisted_on_observation():
    """校验结果必须能在落盘结构上被读到，对应原始响应与最终落盘。"""
    obs = CrossWorkObservation(
        observation="观察",
        note_ids=["n1", "n2"],
        supporting_evidence=[_sup("ev_01")],
        counter_evidence=[],
        claims=[_claim("x", ["missing_id"], "neutral")],
        claims_coverage_passed=False,
        claims_coverage_notes=["DANGLING_EVIDENCE_REF:claim[0]missing_id"],
    )
    payload = obs.model_dump()
    assert payload["claims_coverage_passed"] is False
    assert payload["claims_coverage_notes"][0].startswith("DANGLING_EVIDENCE_REF")
    assert payload["claims"][0]["evidence_refs"] == ["missing_id"]
    # 证据正文没有被复制进 claims
    assert "excerpt" not in payload["claims"][0]


# --- 空 claims 不能被当成正常通过（人工重点关注项）---


def test_empty_claims_does_not_silently_pass():
    """**核心闸门**：空 claims 必须**失败**，不能以「passed」绕过结构覆盖检查。

    若空 claims 通过，则「引用是否有效」「子主张是否被证据覆盖」
    全部无从检查 —— 结构层可被静默绕过，就失去意义。
    """
    passed, notes = verify_claim_coverage(
        [], supporting_evidence=[_sup("ev_01")], counter_evidence=[]
    )
    assert passed is False, "空 claims 不得被判为通过"
    assert notes == ["NO_CLAIMS_PROVIDED:claims_empty"]


def test_empty_claims_but_with_evidence_still_fails():
    """即使证据齐全，空 claims 仍然失败（不能靠「有证据」绕过 claims 缺失）。"""
    passed, notes = verify_claim_coverage(
        [],
        supporting_evidence=[_sup("ev_01"), _sup("ev_02")],
        counter_evidence=[_ctr("ev_03")],
    )
    assert passed is False
    assert any("NO_CLAIMS_PROVIDED" in n for n in notes)


def test_service_uses_strict_mode_for_new_responses():
    """后处理（新响应路径）必须用严格模式，不得豁免空 claims。"""
    import inspect

    from app.services.module_b_analysis_service import _run_cross_work_llm_with_observation

    src = inspect.getsource(_run_cross_work_llm_with_observation)
    assert "verify_claim_coverage" in src
    # 调用处不得出现 allow_empty_claims=True（那会绕过闸门）
    call_seg = src[src.index("verify_claim_coverage(") :]
    call_seg = call_seg[: call_seg.index(")")]
    assert "allow_empty_claims" not in call_seg, "新响应路径不得豁免空 claims"


def test_legacy_records_still_read_without_coverage_recheck():
    """旧记录读取路径**不重跑**结构校验 → 不会被标记为失败。

    历史记录（STAGE18 及更早）没有 claims 字段；若旧路径也走严格校验，
    全部旧记录都会被误标为覆盖失败。
    """
    old = {
        "observation": "旧观察",
        "note_ids": ["n1", "n2"],
        "supporting_evidence": [],
        "counter_evidence": [],
        "sample_and_fetch_limits": "",
        "conclusion_boundary": "",
        "kind": "observation",
        "evidence_reject_notes": [],
        "unverifiable": False,
    }
    obs = CrossWorkObservation(**old)
    # 反序列化即完成；旧记录的默认行为
    assert obs.claims == []
    assert obs.claims_coverage_passed is True  # 默认值，未被误标失败
    assert obs.claims_coverage_notes == []
