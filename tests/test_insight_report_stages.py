"""整理层（ABC → 研究报告）的结构与来源校验测试。

全部用 Fake LLM，**不调用真实模型**。覆盖：

- 正常路径：章节与主题解析，各层状态由程序判定。
- `sections` 为空 / 小节没有主题 ⇒ violation。
- `source_refs` 引用不存在的编号 ⇒ violation。
- `source_refs` 的键与编号前缀不符（如 `b` 里放 `A1`）⇒ violation。
- `evidence_refs` 不属于所引用条目 ⇒ violation。
- 各层状态：`ok` / `empty` / `failed` / `not_run` **四态可分**。
- 截断（`finish_reason='length'`）⇒ 失败，不当作成功。
- 不碰 `a_layer.json` / `b_layer.json` / `c_layer.json`。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from app.services.research.insight_report_stages import (
    PROMPT_REPORT,
    ReportValidationError,
    build_report_prompt,
    c_block,
    c_index,
    layer_states,
    merged_index,
    run_report,
    status_block,
    validate_report,
    visible_by_item,
)

PROMPT = (
    "R {subject} {task_goal} {content_angle}\n{a_block}\n{b_block}\n{c_block}\n{status_block}"
)
NOTE_A = "6afc9b8b00000000230119c5"
NOTE_B = "6a75c7f50000000028033b1e"
NOTE_C = "697703d40000000022033a0e"


def _a_payload(a2: Any = "default", ok: bool = True, error: str = "") -> Dict[str, Any]:
    if a2 == "default":
        a2 = {
            "summary": "一句话结论",
            "overview": "整体讨论面貌",
            "limitations": "只看得到议题描述",
            "topics": [
                {
                    "name": "职场透支与辞职",
                    "description": "加班致身心崩溃后离开",
                    "interpretation": "有人被迫离开，有人两难",
                    "relevance": "direct",
                    "evidence_refs": [f"{NOTE_A}#1", f"{NOTE_B}#14"],
                    "counter_evidence_refs": [],
                }
            ],
            "controversy_axes": [],
            "discussion_patterns": [],
            "notable_phenomena": [],
        }
    payload: Dict[str, Any] = {"ok": ok}
    if a2 is not None:
        payload["a2"] = a2
    if error:
        payload["a2_error"] = error
    return payload


def _b_payload(insights: Any = "default") -> Dict[str, Any]:
    if insights == "default":
        insights = [
            {
                "level": "cross_group",
                "title": "身心症状下的求助受阻",
                "content": "想求助但被费用与家人评价挡住",
                "shared_ground": "都需要专业帮助",
                "differences": "组1强调躯体化，组2强调就医门槛",
                "source_insight_ids": [f"{NOTE_A[:8]}-i1"],
                "status": "active",
            }
        ]
    return {
        "summary": {"ok": True},
        "records": [{"note_id": NOTE_A, "source_indices": [5, 6]}],
        "stage1": {"notes": [{"note_id": NOTE_A, "insights": [{"title": "t", "source_record_ids": [0]}]}]},
        "final_insights": insights,
    }


def _c_payload(opps: Any = "default", ok: bool = True, error: str = "") -> Dict[str, Any]:
    if opps == "default":
        opps = [
            {
                "title": "方法都懂，卡在启动那一步",
                "what": "能列出自救办法，但启动不了",
                "why": "讨论把自救当成步骤问答，亲历者卡在启动",
                "angle": "讲方法失效的具体环节",
                "derived_from": {"a_topics": ["A1"], "b_insights": ["B1"]},
                "evidence_refs": [f"{NOTE_C}#3", f"{NOTE_A}#7"],
                "evidence_count": 2,
                "note_count": 2,
                "concentration": False,
            }
        ]
    payload: Dict[str, Any] = {"ok": ok, "opportunities": opps}
    if error:
        payload["error"] = error
    return payload


def _theme(**over: Any) -> Dict[str, Any]:
    base = {
        "title": "卡点不在方法而在启动",
        "body": "讨论层把自救讲成步骤，亲历者却卡在想动动不了。",
        "source_refs": {"a": ["A1"], "b": ["B1"], "c": ["C1"]},
        "evidence_refs": [f"{NOTE_A}#1"],
    }
    base.update(over)
    return base


def _payload(sections: Any = "default", summary: str = "整体判断") -> str:
    if sections == "default":
        sections = [{"title": "一、卡在哪里", "themes": [_theme()]}]
    return json.dumps(
        {"summary": summary, "sections": sections, "open_questions": [], "limitations": []},
        ensure_ascii=False,
    )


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


# ── 渲染与索引 ────────────────────────────────────────────────────────


def test_blocks_use_stable_indexes():
    prompt = build_report_prompt(
        PROMPT,
        _a_payload(),
        _b_payload(),
        _c_payload(),
        {"subject": "低谷", "task_goal": "了解经历", "content_angle": "亲历"},
    )
    assert "A1 | 职场透支与辞职" in prompt
    assert "B1 | cross_group | 身心症状下的求助受阻" in prompt
    assert "C1 | 方法都懂，卡在启动那一步" in prompt
    assert "整体讨论：已完成" in prompt


def test_c_index_and_merged_index():
    a, b, c = _a_payload(), _b_payload(), _c_payload()
    assert set(c_index(c)) == {"C1"}
    idx = merged_index(a, b, c)
    assert {"A1", "B1", "C1"} <= set(idx)
    assert f"{NOTE_C}#3" in idx["C1"]["coords"]


def test_c_block_marks_empty():
    assert "（本批没有形成创作机会）" in c_block({"opportunities": []})


# ── 各层状态：四态可分 ───────────────────────────────────────────────


def test_layer_states_ok():
    assert layer_states(_a_payload(), _b_payload(), _c_payload()) == {
        "a": "ok",
        "b": "ok",
        "c": "ok",
    }


def test_layer_states_failed_vs_empty_are_distinct():
    # A2 失败（即使 A1 有成果）⇒ failed
    assert layer_states(_a_payload(a2=None, ok=False, error="boom"), _b_payload(), _c_payload())[
        "a"
    ] == "failed"
    # A 跑完了但没有 a2，且没有失败标记 ⇒ empty
    assert layer_states(_a_payload(a2=None), _b_payload(), _c_payload())["a"] == "empty"
    # B 没有洞察但 summary.ok=True ⇒ empty
    assert layer_states(_a_payload(), _b_payload(insights=[]), _c_payload())["b"] == "empty"
    # B summary.ok=False ⇒ failed（即使还有 final_insights）
    b = _b_payload()
    b["summary"] = {"ok": False}
    assert layer_states(_a_payload(), b, _c_payload())["b"] == "failed"
    # C 失败 vs 空
    assert layer_states(_a_payload(), _b_payload(), _c_payload(opps=[], ok=False))["c"] == "failed"
    assert layer_states(_a_payload(), _b_payload(), _c_payload(opps=[]))["c"] == "empty"
    # 未运行
    assert layer_states(None, None, None) == {"a": "not_run", "b": "not_run", "c": "not_run"}


def test_layer_states_failure_marker_wins_over_partial_content():
    """⚠️ 失败标记优先于「有一些内容」：A1 成功但 A2 失败 ⇒ A 未交付。"""
    a = _a_payload(a2=None, ok=False, error="A2 boom")
    a["a1"] = {"profiles": [{"note_id": NOTE_A}]}  # A1 的成果仍在
    assert layer_states(a, _b_payload(), _c_payload())["a"] == "failed"

    # B 有 final_insights 但 summary.ok=False ⇒ failed
    b = _b_payload()
    b["summary"] = {"ok": False}
    assert layer_states(_a_payload(), b, _c_payload())["b"] == "failed"

    # C 有 opportunities 但 ok=False ⇒ failed
    c = _c_payload(ok=False, error="save failed")
    assert layer_states(_a_payload(), _b_payload(), c)["c"] == "failed"


def test_status_block_distinguishes_states():
    text = status_block({"a": "ok", "b": "failed", "c": "not_run"})
    assert "整体讨论：已完成" in text
    assert "用户洞察：运行失败" in text
    assert "创作机会：未运行" in text
    assert "如实说明" in text


# ── 校验 ─────────────────────────────────────────────────────────────


def test_valid_report_passes():
    violations, warnings = validate_report(
        json.loads(_payload()), _a_payload(), _b_payload(), _c_payload()
    )
    assert violations == []
    # 跨层 ⇒ 不产生单层 warning
    assert not any("单一层" in w for w in warnings)


def test_empty_sections_is_violation():
    violations, _ = validate_report(
        {"summary": "s", "sections": []}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("sections" in v for v in violations)


def test_section_without_themes_is_violation():
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": []}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("themes" in v for v in violations)


def test_unknown_source_ref_is_violation():
    theme = _theme(source_refs={"a": ["A99"], "b": ["B1"]})
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("不存在的编号" in v for v in violations)


def test_source_ref_key_prefix_mismatch_is_violation():
    theme = _theme(source_refs={"b": ["A1"]})
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("不属于该键" in v for v in violations)


def test_unknown_source_key_is_violation():
    theme = _theme(source_refs={"a": ["A1"], "d": ["B1"]})
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("未知的键" in v for v in violations)


def test_source_refs_must_cite_something():
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [_theme(source_refs={})]}]},
        _a_payload(),
        _b_payload(),
        _c_payload(),
    )
    assert any("没有引用任何条目" in v for v in violations)


def test_evidence_outside_source_refs_is_violation():
    theme = _theme(source_refs={"c": ["C1"]}, evidence_refs=[f"{NOTE_B}#7"])
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("不是 source_refs 所引用条目的证据" in v for v in violations)


def test_duplicate_evidence_is_violation():
    theme = _theme(evidence_refs=[f"{NOTE_A}#1", f"{NOTE_A}#1"])
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("坐标重复" in v for v in violations)


def test_single_layer_theme_is_warning_only():
    theme = _theme(source_refs={"b": ["B1"]}, evidence_refs=[])
    violations, warnings = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert violations == []
    assert any("单一层" in w for w in warnings)


def test_evidence_required_when_cited_item_shows_coords():
    """H1：引用的条目在输入里展示了坐标 ⇒ 主题必须给出证据。"""
    theme = _theme(source_refs={"a": ["A1"]}, evidence_refs=[])
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("所引条目提供了可见证据坐标" in v for v in violations)


def test_evidence_not_required_for_bc_only_theme():
    """只引用 B/C 时模型看不到坐标 ⇒ 不因缺少证据判失败。"""
    theme = _theme(source_refs={"b": ["B1"], "c": ["C1"]}, evidence_refs=[])
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert violations == []


def test_evidence_must_be_visible_next_to_cited_item():
    """坐标真实存在、但只随**别的**条目出现 ⇒ 不算模型可见的证据。

    B1 的坐标来自 `records` 里的 NOTE_A#5/#6，而 A1 的区段只展示 NOTE_A#1 与 NOTE_B#14。
    """
    b_coord = next(iter(merged_index(_a_payload(), _b_payload(), _c_payload())["B1"]["coords"]))
    theme = _theme(source_refs={"a": ["A1"], "b": ["B1"]}, evidence_refs=[b_coord])
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("模型不可见" in v for v in violations)


def test_visible_coords_are_per_item_not_global():
    """同一条坐标出现在 Prompt 别处，不算这个条目可见（B 区块不展示坐标）。"""
    visible = visible_by_item(_a_payload(), _b_payload(), _c_payload())
    assert visible["A1"]
    assert visible["B1"] == set()
    assert visible["C1"] == set()


def test_side_evidence_is_not_citable_for_axis():
    """⚠️ 真实故障回归：争议轴 `sides[].evidence_refs` 从不渲染给模型。

    `a_block` 只显示立场文字与 note_ids，不显示立场自带的坐标。
    若把它们算进该轴的可引用坐标，模型引用后必然被判「模型不可见」，
    形成无法避免的违规（真实运行 X3 即如此）。
    """
    a = _a_payload(
        a2={
            "summary": "s",
            "overview": "o",
            "limitations": "l",
            "topics": [],
            "controversy_axes": [
                {
                    "axis": "合租是否更不安全",
                    "description": "两种说法",
                    "sides": [
                        {"stance": "室友才是风险", "evidence_refs": [f"{NOTE_A}#18"]}
                    ],
                }
            ],
            "discussion_patterns": [],
            "notable_phenomena": [],
        }
    )
    index = merged_index(a, _b_payload(), _c_payload())
    assert index["X1"]["coords"] == set()
    # 因此校验不会要求模型给出它看不到的坐标
    theme = _theme(source_refs={"a": ["X1"]}, evidence_refs=[])
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, a, _b_payload(), _c_payload()
    )
    assert not any("可见证据坐标" in v for v in violations)


def test_retry_with_equal_violations_keeps_first_result():
    """违规数相等时不替换：重试可能是同样多的问题、更差的内容。"""
    first = _payload(sections=[{"title": "一", "themes": [_theme(body="")]}])
    second = _payload(sections=[{"title": "二", "themes": [_theme(title="")]}])
    llm = _FakeLLM([_Resp(first), _Resp(second)])
    with pytest.raises(ReportValidationError) as exc:
        run_report(
            _a_payload(),
            _b_payload(),
            _c_payload(),
            {"subject": "s", "task_goal": "g", "content_angle": "c"},
            prompts={PROMPT_REPORT: PROMPT},
            llm_factory=_factory(llm),
        )
    assert "一" in exc.value.raw and "二" not in exc.value.raw


def test_coverage_warning_lists_uncited_items():
    """未被任何主题引用的条目要作为 warning 列出（不算违规）。"""
    b = _b_payload(
        insights=[
            {
                "level": "standalone",
                "title": "安全威胁后的恐惧",
                "content": "人身安全事件后不敢外出",
                "status": "active",
            },
            {
                "level": "standalone",
                "title": "中年疲惫",
                "content": "持续疲惫与休息羞耻",
                "status": "active",
            },
        ]
    )
    violations, warnings = validate_report(
        {"sections": [{"title": "一", "themes": [_theme()]}]}, _a_payload(), b, _c_payload()
    )
    assert violations == []
    coverage = [w for w in warnings if "未被任何主题引用" in w]
    assert any("B 洞察 1/2" in w and "B2" in w for w in coverage)
    # 已被引用的 B1 不出现在未覆盖列表里
    assert not any("B1、" in w or "B1）" in w for w in coverage)


def test_no_coverage_warning_when_everything_cited():
    a = _a_payload()
    a["a2"]["topics"].append(
        {
            "name": "第二个议题",
            "description": "描述",
            "relevance": "direct",
            "evidence_refs": [],
            "counter_evidence_refs": [],
        }
    )
    theme = _theme(source_refs={"a": ["A1", "A2"], "b": ["B1"], "c": ["C1"]}, evidence_refs=[])
    _, warnings = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, a, _b_payload(), _c_payload()
    )
    assert not any("未被任何主题引用" in w for w in warnings)


def test_missing_title_is_violation():
    theme = _theme(title="")
    violations, _ = validate_report(
        {"sections": [{"title": "一", "themes": [theme]}]}, _a_payload(), _b_payload(), _c_payload()
    )
    assert any("title 缺失" in v for v in violations)


# ── 主流程 ───────────────────────────────────────────────────────────


def test_run_report_ok_path():
    llm = _FakeLLM([_Resp(_payload())])
    out = run_report(
        _a_payload(),
        _b_payload(),
        _c_payload(),
        {"subject": "低谷", "task_goal": "了解经历", "content_angle": "亲历"},
        prompts={PROMPT_REPORT: PROMPT},
        llm_factory=_factory(llm),
    )
    assert out["summary"] == "整体判断"
    assert len(out["sections"]) == 1
    assert out["layer_states"] == {"a": "ok", "b": "ok", "c": "ok"}
    assert out["finish_reason"] == "stop"


def test_run_report_retries_once_then_succeeds():
    bad = _payload(sections=[{"title": "一", "themes": [_theme(source_refs={"a": ["A99"]})]}])
    llm = _FakeLLM([_Resp(bad), _Resp(_payload())])
    out = run_report(
        _a_payload(),
        _b_payload(),
        _c_payload(),
        {"subject": "s", "task_goal": "g", "content_angle": "c"},
        prompts={PROMPT_REPORT: PROMPT},
        llm_factory=_factory(llm),
    )
    assert len(llm.calls) == 2
    assert "未通过校验" in llm.calls[1]["prompt"]
    assert out["sections"]


def test_run_report_fails_when_truncated():
    # `_invoke_json` 自身会在 finish_reason 非正常时重试 ⇒ 给两次截断响应。
    llm = _FakeLLM([
        _Resp(_payload(), finish_reason="length"),
        _Resp(_payload(), finish_reason="length"),
    ])
    with pytest.raises(ReportValidationError) as exc:
        run_report(
            _a_payload(),
            _b_payload(),
            _c_payload(),
            {"subject": "s", "task_goal": "g", "content_angle": "c"},
            prompts={PROMPT_REPORT: PROMPT},
            llm_factory=_factory(llm),
        )
    assert "finish_reason" in str(exc.value)


def test_run_report_fails_after_retry_still_invalid():
    bad = _payload(sections=[])
    llm = _FakeLLM([_Resp(bad), _Resp(bad)])
    with pytest.raises(ReportValidationError) as exc:
        run_report(
            _a_payload(),
            _b_payload(),
            _c_payload(),
            {"subject": "s", "task_goal": "g", "content_angle": "c"},
            prompts={PROMPT_REPORT: PROMPT},
            llm_factory=_factory(llm),
        )
    assert exc.value.violations
