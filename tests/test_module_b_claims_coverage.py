"""甲阶段：跨作品层 claims 结构覆盖**可观测性**的测试。

## 覆盖的判据

1. **状态区分**：能准确区分「没有生成」「没有必要生成」「生成了但校验失败」
   「生成了且通过」四种情形；**部分缺失也算 missing**。
2. **历史数据保护**：claims 契约落地前生成的记录**不得**被追溯标记为 missing/failed。
3. **不覆盖原步骤状态**：`claims_coverage` 不参与整体状态推导（正交性）。
4. **分子/分母保留**：统计里保留实际分子分母，不只给百分比；
   缺失数量与结构失败数量**分别统计、分别保留**。
5. **悬空引用检测**：结构问题能被正确识别为 failed（用独立测试数据验证，
   **不要求生产报告出现错误**）。
6. **不做语义蕴含判断**：本模块只做结构检查，不判断引用内容是否真的证明子主张。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from app.services.module_b_claims_coverage import (
    CLAIMS_CONTRACT_INTRODUCED_AT,
    CLAIMS_COVERAGE_STATES,
    classify_claims_coverage,
    coverage_note_line,
    coverage_summary,
    is_pre_contract_record,
)

# 契约落地之后的记录时间戳（用于新链路）。
POST_CONTRACT_TS = "2026-11-22T18:00:00"
# 契约落地之前的记录时间戳（历史数据）。
PRE_CONTRACT_TS = "2026-11-21T13:00:00"


def _obs(
    *,
    claims: List[Dict[str, Any]] | None = None,
    notes: List[str] | None = None,
    passed: bool | None = True,
) -> Dict[str, Any]:
    """构造一个观察（dict 形态，验证 dict/object 双兼容）。"""
    return {
        "observation": "观察正文",
        "claims": claims if claims is not None else [],
        "claims_coverage_notes": notes if notes is not None else [],
        "claims_coverage_passed": passed,
    }


def _claim(text: str = "子主张", refs: List[str] | None = None) -> Dict[str, Any]:
    return {
        "text": text,
        "evidence_refs": refs if refs is not None else ["ev_01"],
        "polarity": "neutral",
    }


# ────────────────────────────── 状态区分 ──────────────────────────────


def test_missing_when_observations_exist_but_no_claims():
    """有跨作品观察但全部没有 claims → missing（结构检查被绕过）。"""
    obs = [_obs(), _obs(), _obs()]
    assert (
        classify_claims_coverage(obs, created_at=POST_CONTRACT_TS) == "missing"
    )


def test_passed_when_all_observations_have_claims_and_no_notes():
    """有 claims 且无失败记录 → passed。"""
    obs = [
        _obs(claims=[_claim("A"), _claim("B")]),
        _obs(claims=[_claim("C")]),
    ]
    assert classify_claims_coverage(obs, created_at=POST_CONTRACT_TS) == "passed"


def test_failed_when_dangling_evidence_ref_present():
    """claims 存在但有悬空引用 → failed。"""
    obs = [
        _obs(claims=[_claim("A")]),
        _obs(claims=[_claim("B")], notes=["DANGLING_EVIDENCE_REF:claim[0]ev_99"]),
    ]
    assert classify_claims_coverage(obs, created_at=POST_CONTRACT_TS) == "failed"


def test_failed_when_coverage_passed_is_false_even_without_notes():
    """coverage_passed=False 但无 notes → 仍算 failed（可观测性缺陷要暴露）。"""
    obs = [_obs(claims=[_claim("A")], passed=False)]
    assert classify_claims_coverage(obs, created_at=POST_CONTRACT_TS) == "failed"


def test_not_applicable_when_no_observations():
    """没有跨作品观察 → not_applicable（没有必要生成）。"""
    assert (
        classify_claims_coverage([], created_at=POST_CONTRACT_TS) == "not_applicable"
    )


def test_not_attempted_when_step_not_run():
    """步骤未执行 → not_attempted。"""
    assert (
        classify_claims_coverage(
            [_obs(claims=[_claim()])], created_at=POST_CONTRACT_TS, step_attempted=False
        )
        == "not_attempted"
    )


def test_all_states_are_from_declared_set():
    """所有产出的状态都必须在声明的取值集合内。"""
    cases = [
        (_obs(), POST_CONTRACT_TS, True),
        (_obs(claims=[_claim()]), POST_CONTRACT_TS, True),
        (_obs(claims=[_claim()], notes=["X"]), POST_CONTRACT_TS, True),
        ([], POST_CONTRACT_TS, True),
        ([], POST_CONTRACT_TS, False),
    ]
    for obs, ts, attempted in cases:
        state = classify_claims_coverage(obs, created_at=ts, step_attempted=attempted)
        assert state in CLAIMS_COVERAGE_STATES


# ────────────────────────── 历史数据保护 ──────────────────────────


def test_pre_contract_record_not_marked_missing():
    """契约落地前的记录，即使没有 claims 也不得标记为 missing。"""
    obs = [_obs(), _obs()]
    assert (
        classify_claims_coverage(obs, created_at=PRE_CONTRACT_TS) == "not_attempted"
    )


def test_pre_contract_record_with_claims_also_not_attempted():
    """契约落地前的记录，即便有 claims 也标 not_attempted（口径统一）。"""
    obs = [_obs(claims=[_claim()])]
    assert (
        classify_claims_coverage(obs, created_at=PRE_CONTRACT_TS) == "not_attempted"
    )


def test_pre_contract_with_dangling_ref_not_marked_failed():
    """历史记录里的结构问题也不得追溯标记为 failed。"""
    obs = [_obs(claims=[_claim()], notes=["DANGLING_EVIDENCE_REF:claim[0]ev_99"])]
    assert (
        classify_claims_coverage(obs, created_at=PRE_CONTRACT_TS) == "not_attempted"
    )


def test_missing_timestamp_is_treated_as_pre_contract():
    """时间戳缺失 → 保守判为 pre-contract（宁可漏标不误标）。"""
    assert is_pre_contract_record(None) is True
    assert is_pre_contract_record("") is True
    assert is_pre_contract_record("   ") is True
    assert classify_claims_coverage([_obs()], created_at=None) == "not_attempted"


def test_contract_introduction_constant_is_sane():
    """契约落地时间常量必须是 2026-11-22 10:43 附近。"""
    assert CLAIMS_CONTRACT_INTRODUCED_AT.startswith("2026-11-22T10:43")


def test_boundary_exactly_at_contract_time_is_post_contract():
    """恰好等于契约落地时刻 → 视为契约后（inclusive）。"""
    ts = CLAIMS_CONTRACT_INTRODUCED_AT
    assert is_pre_contract_record(ts) is False
    assert classify_claims_coverage([_obs()], created_at=ts) == "missing"


def test_space_separated_timestamp_is_parsed():
    """时间戳用空格分隔时也能正确比较。"""
    assert is_pre_contract_record("2026-11-21 13:00:00") is True
    assert is_pre_contract_record("2026-11-23 13:00:00") is False


# ──────────────────── 与原步骤状态的正交性 ────────────────────


def test_claims_coverage_not_in_core_or_optional_steps():
    """claims_coverage 不得参与整体状态推导（必须是正交的观测项）。"""
    from app.models.module_b_analysis import CORE_STEPS, OPTIONAL_STEPS

    assert "claims_coverage" not in CORE_STEPS
    assert "claims_coverage" not in OPTIONAL_STEPS


def test_missing_claims_does_not_change_run_status():
    """claims 缺失不得把 completed 的运行改成 partial/failed。"""
    from app.models.module_b_analysis import compute_run_status

    step_status = {
        "data_check": "completed",
        "single_note_comments": "completed",
        "content_structure": "completed",
        "reader_needs": "completed",
        "cross_work": "completed",
        "experience_candidates": "completed",
        "claims_coverage": "missing",
    }
    status = compute_run_status(step_status, has_results=True)
    assert status == "completed"


# ────────────────────────── 分子/分母统计 ──────────────────────────


def test_summary_keeps_numerator_and_denominator():
    """统计必须保留实际分子分母，不能只给百分比。"""
    obs = [
        _obs(claims=[_claim("A"), _claim("B")]),
        _obs(),
        _obs(claims=[_claim("C")]),
    ]
    s = coverage_summary(obs)
    assert s["observations_total"] == 3
    assert s["observations_with_claims"] == 2
    assert s["observations_missing_claims"] == 1
    assert s["claims_total"] == 3
    assert s["observations_failed"] == 0


def test_summary_counts_failed_observations():
    """失败观察数被正确统计。"""
    obs = [
        _obs(claims=[_claim()], notes=["DANGLING_EVIDENCE_REF:claim[0]ev_99"]),
        _obs(claims=[_claim()]),
    ]
    s = coverage_summary(obs)
    assert s["observations_failed"] == 1
    assert s["observations_with_claims"] == 2


def test_summary_on_empty_list():
    """空观察列表 → 全零。"""
    s = coverage_summary([])
    assert s == {
        "observations_total": 0,
        "observations_with_claims": 0,
        "observations_missing_claims": 0,
        "observations_failed": 0,
        "claims_total": 0,
    }


# ────────────────────────── 说明行生成 ──────────────────────────


@pytest.mark.parametrize(
    "state",
    ["passed", "missing", "failed", "not_applicable", "not_attempted"],
)
def test_note_line_generated_for_every_state(state):
    """每个状态都要能生成一行说明。"""
    line = coverage_note_line(state, coverage_summary([_obs()]))
    assert isinstance(line, str) and line.strip()


def test_note_line_mentions_missing_phrase():
    """missing 状态的说明必须点明"结构覆盖检查被绕过"。"""
    line = coverage_note_line("missing", coverage_summary([_obs(), _obs()]))
    assert "claims_coverage=missing" in line


def test_note_line_for_not_attempted_mentions_pre_contract():
    """not_attempted 的说明必须点明是契约落地前的记录。"""
    line = coverage_note_line("not_attempted", coverage_summary([]))
    assert "契约落地前" in line


# ────────────────────── 对象形态兼容（dict / object）──────────────────────


class _ObjObs:
    def __init__(self, claims, notes, passed):
        self.claims = claims
        self.claims_coverage_notes = notes
        self.claims_coverage_passed = passed


def test_object_shape_observations_are_supported():
    """观察是 pydantic 对象形态时同样能正确判定。

    语义口径与 dict 形态一致：**全部**没有 claims → missing；
    **部分**没有 claims → missing（同样）；全部有 claims 且无失败 → passed。
    """
    # 全无 claims → missing
    obs_all_missing = [_ObjObs([], [], True), _ObjObs([], [], True)]
    assert (
        classify_claims_coverage(obs_all_missing, created_at=POST_CONTRACT_TS)
        == "missing"
    )
    # 混合（有 claims 的 + 无 claims 的）→ missing（部分缺失同样算）
    obs_mixed = [_ObjObs([_claim()], [], True), _ObjObs([], [], True)]
    assert classify_claims_coverage(obs_mixed, created_at=POST_CONTRACT_TS) == "missing"
    # 全部有 claims 且通过 → passed
    obs_all_present = [_ObjObs([_claim()], [], True), _ObjObs([_claim()], [], True)]
    assert (
        classify_claims_coverage(obs_all_present, created_at=POST_CONTRACT_TS)
        == "passed"
    )


def test_mixed_observations_are_missing_not_passed():
    """**部分**缺失（有 claims 的 + 无 claims 的）→ missing（不是 passed）。

    这是甲阶段验收前核查确认的缺陷回归守卫：
    原实现只在「**全部**无 claims」时才判 missing，
    导致「3 有 claims + 2 无、无结构错误」被误判为 `passed` ——
    恰好重演了甲要解决的"部分缺失被静默放过"问题。
    """
    obs = [_obs(claims=[_claim()]), _obs(claims=[_claim()]), _obs(),
           _obs(claims=[_claim()]), _obs()]
    assert classify_claims_coverage(obs, created_at=POST_CONTRACT_TS) == "missing"


def test_partial_missing_with_dangling_ref_is_failed():
    """部分缺失 + 悬空引用并存 → failed（结构失败优先于 missing）。"""
    obs = [
        _obs(claims=[_claim()], notes=["DANGLING_EVIDENCE_REF:claim[0]ev_99"],
             passed=False),
        _obs(),
        _obs(),
    ]
    assert classify_claims_coverage(obs, created_at=POST_CONTRACT_TS) == "failed"


def test_partial_missing_with_dangling_ref_keeps_both_counts():
    """部分缺失 + 悬空引用并存时，summary 必须同时保留缺失数量与失败数量。"""
    obs = [
        _obs(claims=[_claim()], notes=["DANGLING_EVIDENCE_REF:claim[0]ev_99"],
             passed=False),
        _obs(),
        _obs(),
    ]
    s = coverage_summary(obs)
    assert s["observations_total"] == 3
    assert s["observations_with_claims"] == 1
    assert s["observations_missing_claims"] == 2
    assert s["observations_failed"] == 1
    # 两种问题都必须可见，不得因状态优先返回 failed 而丢失缺失信息
    assert s["observations_missing_claims"] > 0
    assert s["observations_failed"] > 0


def test_missing_claims_field_value_is_correct():
    """`observations_missing_claims` 字段及其数值正确。"""
    # 部分缺失
    s = coverage_summary([_obs(claims=[_claim()]), _obs(), _obs()])
    assert s["observations_missing_claims"] == 2
    assert s["observations_missing_claims"] == (
        s["observations_total"] - s["observations_with_claims"]
    )
    # 全部缺失
    s2 = coverage_summary([_obs(), _obs()])
    assert s2["observations_missing_claims"] == 2
    # 全部有 claims
    s3 = coverage_summary([_obs(claims=[_claim()]), _obs(claims=[_claim()])])
    assert s3["observations_missing_claims"] == 0


def test_partial_missing_note_does_not_say_all_missing():
    """部分缺失的说明不得出现「均未产出」这类不准确表述。"""
    obs = [_obs(claims=[_claim()]), _obs(), _obs()]
    state = classify_claims_coverage(obs, created_at=POST_CONTRACT_TS)
    line = coverage_note_line(state, coverage_summary(obs))
    assert "均未产出" not in line
    assert "未产出 claims" in line
    # 必须点明是部分缺失（带数量）
    assert "2" in line


def test_all_missing_note_says_all_missing():
    """全部缺失时说明应使用「均未产出」表述（与部分缺失区分开）。"""
    obs = [_obs(), _obs()]
    state = classify_claims_coverage(obs, created_at=POST_CONTRACT_TS)
    line = coverage_note_line(state, coverage_summary(obs))
    assert "均未产出 claims" in line


def test_failed_note_mentions_both_problem_types_when_both_present():
    """缺失与结构失败并存时，failed 说明必须同时提到两类问题。"""
    obs = [
        _obs(claims=[_claim()], notes=["DANGLING_EVIDENCE_REF:claim[0]ev_99"],
             passed=False),
        _obs(),
    ]
    state = classify_claims_coverage(obs, created_at=POST_CONTRACT_TS)
    line = coverage_note_line(state, coverage_summary(obs))
    assert "结构覆盖问题" in line
    assert "未产出 claims" in line


def test_object_shape_with_notes_is_failed():
    """对象形态下有 notes → failed。"""
    obs = [_ObjObs([_claim()], ["DANGLING_EVIDENCE_REF:claim[0]ev_99"], False)]
    assert classify_claims_coverage(obs, created_at=POST_CONTRACT_TS) == "failed"


# ────────────────────── 边界：不做语义蕴含判断 ──────────────────────


def test_module_does_not_perform_semantic_entailment():
    """本模块只做结构检查 —— 不得引入任何语义蕴含判断的入口。

    这是对 STAGE18C 定义的守卫：B 方案是「结构覆盖验证器」，
    不是「证据蕴含验证器」。
    """
    import inspect

    src = inspect.getsource(classify_claims_coverage)
    # 不得出现语义蕴含相关的关键词（这些属于另一次 LLM 调用才可能做的事）
    for banned in ("entail", "蕴含", "semantic_similar", "verify_meaning"):
        assert banned not in src.lower()
