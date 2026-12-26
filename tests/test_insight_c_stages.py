"""C 层（创作机会分析）的结构与证据校验测试。

全部用 Fake LLM，**不调用真实模型**。覆盖：

- 正常路径：机会解析、派生计数由程序算出。
- 空 `opportunities` ⇒ 重试一次后仍空则失败，且错误里带原始响应。
- `evidence_refs` 超出 `derived_from` 的证据子集 ⇒ violation。
- `derived_from` 引用不存在的编号 ⇒ violation。
- 截断（`finish_reason='length'` 或结构不完整）⇒ 失败，不当作成功。
- 单来源机会 ⇒ 产生 warning，但不判失败。
- 疑似统计数字 ⇒ violation。
- 不碰 `a_layer.json` / `b_layer.json` / `a2_debug.json`。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from app.services.research.insight_c_stages import (
    CValidationError,
    a_index,
    allowed_c_evidence,
    attach_counts,
    b_index,
    build_c_prompt,
    run_c,
    validate_opportunities,
)

PROMPT = "C-TEMPLATE {subject} {task_goal} {content_angle}\n{a_block}\n{b_block}"
NOTE_A = "6afc9b8b00000000230119c5"
NOTE_B = "6a75c7f50000000028033b1e"


def _a_payload() -> Dict[str, Any]:
    return {
        "a2": {
            "summary": "一句话结论",
            "overview": "整体讨论面貌",
            "limitations": "只看得到议题描述",
            "topics": [
                {
                    "name": "职场透支与辞职",
                    "description": "加班致身心崩溃后离开",
                    "interpretation": "有人被迫离开，有人两难",
                    "relevance": "direct",
                    "merged_from": [f"{NOTE_A}-t1"],
                    "by_source": [{"note_id": NOTE_A, "contribution": "裸辞休整"}],
                    "evidence_refs": [f"{NOTE_A}#1", f"{NOTE_B}#14"],
                    "counter_evidence_refs": [],
                }
            ],
            "controversy_axes": [
                {
                    "axis": "低谷的成因",
                    "description": "个人努力还是环境结构",
                    "sides": [
                        {
                            "stance": "环境为主",
                            "note_ids": [NOTE_A],
                            "evidence_refs": [f"{NOTE_A}#3"],
                        }
                    ],
                    "evidence_refs": [f"{NOTE_A}#3"],
                }
            ],
            "discussion_patterns": [],
            "notable_phenomena": [],
        }
    }


def _b_payload() -> Dict[str, Any]:
    return {
        "records": [
            {"note_id": NOTE_A, "source_indices": [5, 6], "observation": "记录一"},
            {"note_id": NOTE_B, "source_indices": [7], "observation": "记录二"},
        ],
        "stage1": {
            "notes": [
                {
                    "note_id": NOTE_A,
                    "insights": [{"title": "健康优先", "source_record_ids": [0]}],
                },
                {
                    "note_id": NOTE_B,
                    "insights": [{"title": "钱是前提", "source_record_ids": [1]}],
                },
            ]
        },
        "final_insights": [
            {
                "level": "cross_group",
                "title": "身心症状下的求助受阻",
                "content": "想求助但被费用与家人评价挡住",
                "source_insight_ids": [f"{NOTE_A[:8]}-i1", f"{NOTE_B[:8]}-i1"],
                "status": "active",
            }
        ],
    }


class _Resp:
    def __init__(self, content: str, finish_reason: str = "stop"):
        self.content = content
        self.response_metadata = {"finish_reason": finish_reason}


class _FakeLLM:
    def __init__(self, replies: List[Any]):
        self.replies = list(replies)
        self.calls: List[Dict[str, Any]] = []

    def invoke(self, prompt: str, **kwargs: Any) -> _Resp:
        self.calls.append({"prompt": prompt, **kwargs})
        if not self.replies:
            raise AssertionError("_FakeLLM 预设响应已用尽")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, _Resp):
            return reply
        return _Resp(str(reply))


def _factory(llm: _FakeLLM):
    def factory(_temperature: float) -> _FakeLLM:
        return llm

    return factory


def _opp(**over: Any) -> Dict[str, Any]:
    base = {
        "title": "争「够不够努力」时，卡点其实在别处",
        "what": "讨论在争「努力够不够」，而真实处境是条件卡住",
        "why": "讨论把问题框成二元对立，但这个框架对处境中的人不成立",
        "angle": "换一个提问方式：不问够不够努力，而问卡在哪一环",
        "derived_from": {"a_topics": ["A1"], "a_axes": ["X1"], "b_insights": ["B1"]},
        "evidence_refs": [f"{NOTE_A}#1", f"{NOTE_A}#5", f"{NOTE_B}#14"],
    }
    base.update(over)
    return base


def _payload(opportunities: List[Dict[str, Any]], summary: str = "整体判断") -> str:
    return json.dumps(
        {"summary": summary, "opportunities": opportunities}, ensure_ascii=False
    )


# ── 渲染与索引 ────────────────────────────────────────────────────────


def test_blocks_use_stable_indexes():
    a, b = _a_payload(), _b_payload()
    prompt = build_c_prompt(
        PROMPT, a, b, {"subject": "低谷", "task_goal": "了解经历", "content_angle": "亲历"}
    )
    assert "A1 | 职场透支与辞职" in prompt
    assert "X1 | 低谷的成因" in prompt
    assert "B1 | cross_group | 身心症状下的求助受阻" in prompt
    assert "（本批没有归纳出讨论形态）" in prompt
    assert "（本批没有特殊现象）" in prompt


def test_indexes_and_allowed_evidence():
    a, b = _a_payload(), _b_payload()
    assert set(a_index(a)) == {"A1", "X1"}
    assert set(b_index(b)) == {"B1"}
    allowed = allowed_c_evidence(a, b)
    assert {1, 3, 5, 6} <= allowed[NOTE_A]
    assert {7, 14} <= allowed[NOTE_B]


# ── 校验 ─────────────────────────────────────────────────────────────


def test_valid_opportunity_passes():
    violations, warnings = validate_opportunities(
        {"summary": "s", "opportunities": [_opp()]}, _a_payload(), _b_payload()
    )
    assert violations == []
    # 证据跨两篇笔记 ⇒ 不产生单来源 warning
    assert not any("单来源" in w for w in warnings)


def test_empty_opportunities_is_violation():
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": []}, _a_payload(), _b_payload()
    )
    assert any("opportunities" in v for v in violations)


def test_evidence_outside_derived_from_is_violation():
    # B1 的反查坐标不含 NOTE_A#1 之外……用一条明显不属于 derived_from 的坐标
    opp = _opp(derived_from={"a_topics": ["A1"], "b_insights": []}, evidence_refs=[f"{NOTE_B}#7"])
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, _a_payload(), _b_payload()
    )
    assert any("不是 derived_from 所引用条目的证据" in v for v in violations)


def test_unknown_derived_id_is_violation():
    opp = _opp(derived_from={"a_topics": ["A99"], "b_insights": ["B99"]})
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, _a_payload(), _b_payload()
    )
    assert any("不存在的编号" in v for v in violations)


def test_phenomena_and_patterns_are_referenceable():
    """A 的特殊现象 / 讨论形态也能被引用（否则它们的证据坐标无法合法出现）。"""
    a, b = _a_payload(), _b_payload()
    a["a2"]["notable_phenomena"] = [
        {"description": "有人质疑熬过去就好", "why_notable": "追问期限", "evidence_refs": [f"{NOTE_A}#9"]}
    ]
    a["a2"]["discussion_patterns"] = [
        {"pattern": "接住式回应", "description": "抱抱与我在", "evidence_refs": [f"{NOTE_B}#2"]}
    ]
    opp = _opp(
        derived_from={"a_phenomena": ["N1"], "a_patterns": ["P1"]},
        evidence_refs=[f"{NOTE_A}#9", f"{NOTE_B}#2"],
    )
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, a, b
    )
    assert violations == []


def test_fake_statistics_is_violation():
    opp = _opp(why="约 80% 的用户认为努力无用")
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, _a_payload(), _b_payload()
    )
    assert any("疑似统计断言" in v for v in violations)


def test_single_source_is_warning_not_failure():
    opp = _opp(evidence_refs=[f"{NOTE_A}#1", f"{NOTE_A}#5"])
    violations, warnings = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, _a_payload(), _b_payload()
    )
    assert violations == []
    assert any("单来源" in w for w in warnings)


def test_duplicate_evidence_is_violation():
    opp = _opp(evidence_refs=[f"{NOTE_A}#1", f"{NOTE_A}#1"])
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, _a_payload(), _b_payload()
    )
    assert any("坐标重复" in v for v in violations)


def test_missing_title_is_violation():
    opp = _opp()
    opp.pop("title")
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, _a_payload(), _b_payload()
    )
    assert any("title" in v for v in violations)


def test_relationship_type_and_length_are_not_judged():
    """关系类型、篇幅、切入点形态都不是判据：极长 why、无 angle、非四类关系都合法。"""
    opp = _opp(
        why="第一层说明。" * 200,
        angle="",
        derived_from={"a_topics": ["A1"], "b_insights": ["B1"]},
    )
    opp.pop("angle")
    violations, _ = validate_opportunities(
        {"summary": "s", "opportunities": [opp]}, _a_payload(), _b_payload()
    )
    assert violations == []


# ── 派生计数 ─────────────────────────────────────────────────────────


def test_attach_counts_is_computed_by_code():
    rows = attach_counts([_opp(), _opp(evidence_refs=[f"{NOTE_A}#1"])])
    assert rows[0]["evidence_count"] == 3
    assert rows[0]["note_count"] == 2
    assert rows[0]["concentration"] is False
    assert rows[1]["note_count"] == 1
    assert rows[1]["concentration"] is True


# ── 主流程 ───────────────────────────────────────────────────────────


def test_run_c_success():
    llm = _FakeLLM([_payload([_opp()])])
    out = run_c(
        _a_payload(),
        _b_payload(),
        {"subject": "低谷", "task_goal": "g", "content_angle": "c"},
        prompts={"insight_creator_opportunity_prompt.txt": PROMPT},
        llm_factory=_factory(llm),
    )
    assert out["summary"] == "整体判断"
    assert len(out["opportunities"]) == 1
    assert out["opportunities"][0]["evidence_count"] == 3
    assert out["finish_reason"] == "stop"


def test_run_c_empty_then_fail_keeps_raw():
    llm = _FakeLLM([_payload([]), _payload([])])
    with pytest.raises(CValidationError) as err:
        run_c(
            _a_payload(),
            _b_payload(),
            {},
            prompts={"insight_creator_opportunity_prompt.txt": PROMPT},
            llm_factory=_factory(llm),
        )
    assert err.value.violations
    assert err.value.raw
    # 第二次回灌的是「空机会」提示，不是违规清单
    assert "没有产出任何机会" in llm.calls[1]["prompt"]


def test_run_c_empty_then_ok_on_retry():
    llm = _FakeLLM([_payload([]), _payload([_opp()])])
    out = run_c(
        _a_payload(),
        _b_payload(),
        {},
        prompts={"insight_creator_opportunity_prompt.txt": PROMPT},
        llm_factory=_factory(llm),
    )
    assert len(out["opportunities"]) == 1


def test_run_c_truncated_is_failure():
    """finish_reason='length' 不得当成功。"""
    llm = _FakeLLM(
        [
            _Resp(_payload([_opp()]), finish_reason="length"),
            _Resp(_payload([_opp()]), finish_reason="length"),
        ]
    )
    with pytest.raises(CValidationError):
        run_c(
            _a_payload(),
            _b_payload(),
            {},
            prompts={"insight_creator_opportunity_prompt.txt": PROMPT},
            llm_factory=_factory(llm),
        )


def test_run_c_incomplete_json_is_failure():
    llm = _FakeLLM(['{"summary": "s", "opportunities": [', '{"summary": "s", "opportunities": ['])
    with pytest.raises(CValidationError):
        run_c(
            _a_payload(),
            _b_payload(),
            {},
            prompts={"insight_creator_opportunity_prompt.txt": PROMPT},
            llm_factory=_factory(llm),
        )


def test_run_c_prefers_better_retry():
    bad = _payload([_opp(derived_from={"a_topics": ["A99"]})])
    llm = _FakeLLM([bad, _payload([_opp()])])
    out = run_c(
        _a_payload(),
        _b_payload(),
        {},
        prompts={"insight_creator_opportunity_prompt.txt": PROMPT},
        llm_factory=_factory(llm),
    )
    assert out["opportunities"][0]["derived_from"]["a_topics"] == ["A1"]
