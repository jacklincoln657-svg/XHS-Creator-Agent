# -*- coding: utf-8 -*-
"""S8 批次 5 · E3：Findings「总体概括」被丢弃的修复（契约测试）。

## 背景（2026-12-02 走查发现）

走查 session 的 `research_topics` 里：

    degraded: ["summary_missing:综合未产出总体概括"]
    summary:  "本次研究未生成总体概括，请直接查看下方各条研究发现。"

用户读不出"这轮结论是什么" —— 只有并列发现，没有全局结论。

## 真实根因（不是"缺兜底"，是数据被丢弃）

| 层 | 状态 |
|---|---|
| LLM 输出 schema | 有 `ResearchSynthesisOut.summary` |
| Prompt | 有 `"summary": "总体概括"` |
| 解析 | `_invoke_synthesis_llm` 返回完整 `out`（含 summary） |
| 综合器 | `synthesize_findings()` 只返回 `(findings, obs)` => summary 丢在这里 |
| 编排层 | `research_topics_service.py` 硬编码 `summary = ""` |
| 组装层 | 检测到空 => 写提示 + `degraded: summary_missing` |

数据一直都在，只是没传下去。

## 本文件锁住什么

| # | 契约 |
|---|---|
| 1 | `synthesize_findings` 必须返回 3 个值（findings, obs, summary） |
| 2 | 模型产出 summary => 原样透出（不裁剪、不改写） |
| 3 | 模型没产出 summary => 返回空串 |
| 4 | 无 LLM / 解析失败 => 返回空串 |
| 5 | 端到端：编排层必须把 summary 接到 `ResearchTopicsResult.summary` |
| 6 | 端到端：summary 非空 => 不得出现 `summary_missing` |
| 7 | 端到端：summary 为空 => 必须出现 `summary_missing`（如实降级） |
| 8 | summary 仍受越界检查保护 |
| 9 | 签名必须如实声明 3 个返回值 |

不调真 LLM：全部用 stub LLM => 零外部依赖、零费用。
"""

from __future__ import annotations

import inspect
import pathlib
import re
import sys
from typing import List

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── 替身 ────────────────────────────────────────────────────────────


def _bundle(note_id: str = "n1", comments: List[str] | None = None):
    from app.models.schemas import NoteBundle

    return NoteBundle(
        note_id=note_id,
        title="测试笔记",
        body="正文内容",
        comments=comments if comments is not None else ["评论A"],
    )


def _ev(ev_id: str, note_id: str, excerpt: str):
    from app.models.research_synthesis_contract import ResearchSynthesisEvidenceItem

    return ResearchSynthesisEvidenceItem(
        evidence_id=ev_id,
        note_id=note_id,
        excerpt=excerpt,
        kind="comment",
    )


def _claim(text: str, ev_ids: List[str]):
    from app.models.research_synthesis_contract import ResearchClaimItem

    return ResearchClaimItem(text=text, evidence_refs=list(ev_ids))


def _synthesis_out(summary: str = ""):
    from app.models.research_synthesis_contract import (
        ResearchSynthesisFinding,
        ResearchSynthesisOut,
    )

    return ResearchSynthesisOut(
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
        ],
        summary=summary,
    )


class _StubLLM:
    """返回固定 JSON 的 LLM 替身。"""

    def __init__(self, summary: str = "") -> None:
        self._summary = summary
        self.calls = 0

    def invoke(self, prompt):
        self.calls += 1
        from langchain_core.messages import AIMessage

        return AIMessage(content=_synthesis_out(self._summary).model_dump_json())


def _work_and_singles():
    from app.services.research import research_synthesis as synth

    b = _bundle()
    return synth.bundle_to_work(b), synth.snapshot_to_single(b)


# ── 1~4：综合器层 ──────────────────────────────────────────────────


def test_returns_three_values():
    """契约 1：必须返回 (findings, obs, summary) 三个值。"""
    from app.services.research.research_synthesis import synthesize_findings

    w, singles = _work_and_singles()
    out = synthesize_findings(
        works=[w],
        singles=[singles],
        allowed_note_ids={"n1"},
        created_at="2026-12-02T00:00:00",
        llm=_StubLLM("总体概括文本"),
    )
    assert isinstance(out, tuple)
    assert len(out) == 3, f"必须返回 3 个值，实际 {len(out)}"
    findings, obs, summary = out
    assert isinstance(findings, list)
    assert isinstance(obs, dict)
    assert isinstance(summary, str)


def test_summary_passthrough_exact():
    """契约 2：模型产出 summary => 原样透出（不裁剪、不改写）。"""
    from app.services.research.research_synthesis import synthesize_findings

    w, singles = _work_and_singles()
    text = "本轮发现：读者对黛玉的敏感标签存在明显分歧，主要集中在两点。"
    _f, _o, summary = synthesize_findings(
        works=[w],
        singles=[singles],
        allowed_note_ids={"n1"},
        created_at="2026-12-02T00:00:00",
        llm=_StubLLM(text),
    )
    assert summary == text, "summary 必须原样透出"


def test_summary_empty_when_model_omits():
    """契约 3：模型没产出 summary => 返回空串。"""
    from app.services.research.research_synthesis import synthesize_findings

    w, singles = _work_and_singles()
    _f, _o, summary = synthesize_findings(
        works=[w],
        singles=[singles],
        allowed_note_ids={"n1"},
        created_at="2026-12-02T00:00:00",
        llm=_StubLLM(""),
    )
    assert summary == "", "模型没产出 => 空串（下游自会写降级提示）"


def test_summary_empty_on_early_returns():
    """契约 4：无 LLM / 解析失败 => 空串 + 仍返回 3 个值。"""
    from app.services.research.research_synthesis import synthesize_findings

    out = synthesize_findings(
        works=[],
        singles=[],
        allowed_note_ids=set(),
        created_at="2026-12-02T00:00:00",
        llm=None,
    )
    assert len(out) == 3, "无 LLM 也必须返回 3 个值"
    assert out[2] == ""

    class _BadLLM:
        def invoke(self, prompt):
            from langchain_core.messages import AIMessage

            return AIMessage(content="这不是 JSON")

    out2 = synthesize_findings(
        works=[],
        singles=[],
        allowed_note_ids=set(),
        created_at="2026-12-02T00:00:00",
        llm=_BadLLM(),
    )
    assert len(out2) == 3, "解析失败也必须返回 3 个值"
    assert out2[2] == "", "解析失败 => 空串"


# ── 5~7：端到端（编排层 => ResearchTopicsResult）───────────────────────


def test_end_to_end_summary_present():
    """契约 5+6：summary 接进结果 => 不再有 summary_missing。"""
    from app.services.research.research_synthesis import build_research_topics_result

    text = "本轮结论：读者对敏感的解读出现两极分化。"
    result = build_research_topics_result(
        findings=[],
        summary=text,
        degraded=[],
    )
    assert result.summary == text
    assert "summary_missing" not in (result.degraded or []), (
        "summary 非空 => 不得出现 summary_missing"
    )


def test_end_to_end_summary_missing_still_degraded():
    """契约 7：summary 为空 => 必须如实降级（不得静默）。"""
    from app.services.research.research_synthesis import build_research_topics_result

    result = build_research_topics_result(
        findings=[],
        summary="",
        degraded=[],
    )
    degraded = result.degraded or []
    assert any(
        str(x).startswith("summary_missing") for x in degraded
    ), f"summary 为空 => 必须记录 summary_missing（如实降级），实际 {degraded}"
    assert "未生成总体概括" in result.summary


def test_orchestration_layer_passes_summary():
    """契约 5 端到端：编排层不得再硬编码 `summary = ""`。"""
    src = (
        ROOT / "app/services/research/research_topics_service.py"
    ).read_text(encoding="utf-8")
    # ⚠️ 不要用 `src.index("synthesize_findings(")` —— 会命中模块 docstring 里的
    #    注释（"整批材料调用 1 次 `synthesize_findings()`"）⇒ 必须找**赋值**那行。
    m = re.search(
        r"^\s*findings,\s*obs,\s*summary\s*=\s*synthesize_findings\(",
        src,
        re.M,
    )
    assert m, "找不到 findings, obs, summary = synthesize_findings(...) 赋值"
    window = src[m.start() : m.start() + 3000]
    assert 'summary = ""' not in window, (
        "编排层不得再硬编码 summary = \"\"（那正是 E3 的根因）"
    )
    # ⚠️ 不靠正则抓整个调用（参数里有嵌套括号）⇒ 改用「调用点之后的窗口」
    #    检查 `summary=summary` 是否出现在 build_research_topics_result 之后。
    call_idx = window.index("build_research_topics_result(")
    after = window[call_idx : call_idx + 1200]
    assert "summary=summary" in after, (
        "编排层必须把 summary 传给 build_research_topics_result"
    )


# ── 8：越界保护仍在 ─────────────────────────────────────────────────


def test_summary_still_overreach_checked():
    """契约 8：summary 仍受越界检查保护（不得绕过 limitations 机制）。"""
    from app.services.research.research_synthesis import build_research_topics_result

    result = build_research_topics_result(
        findings=[],
        summary="所有读者一致认为黛玉就是敏感。",
        notes_used=3,
        degraded=[],
    )
    assert result.limitations, "越界 summary 必须写进 limitations"


# ── 9：签名契约（防止未来又被改回 2 个值）───────────────────────────


def test_signature_has_three_return_values():
    """契约 9：签名必须如实声明 3 个返回值。"""
    from app.services.research.research_synthesis import synthesize_findings

    sig = inspect.signature(synthesize_findings)
    ann = str(sig.return_annotation)
    assert "Tuple" in ann, f"返回注解必须是 Tuple，实际 {ann}"
    # ⚠️ 不要数逗号（`Dict[str, Any]` 内部也有逗号）⇒ 用 typing 解析
    # ⚠️ `from __future__ import annotations` ⇒ 注解是**字符串** ⇒ 必须 get_type_hints
    from typing import get_args, get_origin, get_type_hints

    hints = get_type_hints(synthesize_findings)
    ret = hints.get("return")
    assert get_origin(ret) is tuple, f"返回注解必须是 tuple，实际 {ret}"
    args = get_args(ret)
    assert len(args) == 3, f"Tuple 必须有 3 个元素，实际 {len(args)}：{args}"
    assert args[2] is str, f"第三个返回值必须是 str，实际 {args[2]}"
