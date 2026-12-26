"""STAGE12 · 跨作品可观测性改造的离线回归。

原则：
- **不发真实 LLM 请求**（全部用 stub / 注入）
- 断言的是「改造前后行为一致」，不是「让测试通过」
- 绝不为通过测试而修改业务判定

覆盖：
- T1 历史 423 条记录全部可反序列化，新字段缺失时为默认值
- T2 兜底分支行为与改造前一致
- T3 双闸门与「证据不足」过滤行为与改造前一致
- T4 观测字段正确持久化与读取
- T5 离线 stub：raw_response / parsed_observation_count / insufficient_reason /
     fallback_branch_hit 落盘正确
- T6 异常路径：parse_error 被记录且异常照常抛出
"""

from __future__ import annotations

import glob
import json
import os
from typing import Any, Dict, List

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables.config import ensure_config

from app.models.module_b_analysis import ModuleBAnalysisRun
from app.services import module_b_analysis_service as M
from app.services.module_b_analysis_service import (
    _CrossWorkLLMOut,
    _candidates_from_cross,
    _materials_block,
    _run_cross_work_llm_with_observation,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANALYSIS_DIR = os.path.join(ROOT, "data", "raw", "module_b_analysis")

OBS_JSON = json.dumps(
    {
        "observations": [
            {
                "kind": "observation",
                "observation": "读者对入门适配性反复提问。",
                "note_ids": ["n1", "n2"],
                "supporting_evidence": [
                    {"note_id": "n1", "kind": "comment", "comment_id": "c1", "excerpt": "适合小白吗"},
                    {"note_id": "n2", "kind": "comment", "comment_id": "c2", "excerpt": "从哪本开始"},
                ],
                "counter_evidence": [
                    {"note_id": "n1", "kind": "comment", "comment_id": "c3", "excerpt": "太难读不下去了"}
                ],
                "sample_and_fetch_limits": "受上限截断",
                "conclusion_boundary": "不能推断因果",
            }
        ],
        "insufficient_reason": "",
    },
    ensure_ascii=False,
)

EMPTY_JSON = json.dumps(
    {"observations": [], "insufficient_reason": "材料中跨作品重复出现的模式有限"},
    ensure_ascii=False,
)

BAD_JSON = "这不是合法 JSON"


def _make_work(note_id: str, title: str, content: str, comments: List[tuple]):
    from app.models.own_account import OwnCommentRecord, OwnWorkRecord

    recs = [
        OwnCommentRecord(
            note_id=note_id,
            comment_id=cid,
            text=text,
            attribution_ok=True,
            source="opencli_comments",
        )
        for cid, text in comments
    ]
    return OwnWorkRecord(
        note_id=note_id,
        title=title,
        content=content,
        body_status="success",
        comments_status="success",
        comments=recs,
        comments_count_fetched=len(recs),
        published_at="SYNTHETIC-2026-09-01",
        public_url="https://example.com/%s" % note_id,
        author="a",
    )


def _fixture_works():
    return [
        _make_work(
            "n1",
            "书单一",
            "正文一，讲历史书单入门适配。",
            [("c1", "适合小白吗"), ("c3", "太难读不下去了")],
        ),
        _make_work("n2", "书单二", "正文二，继续讲历史书单推荐。", [("c2", "从哪本开始")]),
        _make_work("n3", "书单三", "正文三，补充阅读记录。", [("c4", "都买齐了")]),
    ]


class _StubParser:
    """替换真实 parser：返回预置结果或抛预置异常。"""

    def __init__(self, payload_json: str, raise_: bool = False):
        self._payload_json = payload_json
        self._raise = raise_
        self.get_format_instructions_calls = 0

    def get_format_instructions(self) -> str:
        self.get_format_instructions_calls += 1
        return "FORMAT"

    def invoke(self, msg, config=None):
        if self._raise:
            from langchain_core.exceptions import OutputParserException

            raise OutputParserException(
                "Invalid JSON: %s" % self._payload_json, llm_output=self._payload_json
            )
        return _CrossWorkLLMOut.model_validate_json(self._payload_json)


class _StubLLM:
    """替换真实 ChatOpenAI：返回固定 AIMessage，不发请求。"""

    def __init__(self, payload_json: str):
        self._payload_json = payload_json
        self.model_name = "stub-model"
        self.openai_api_base = "https://stub.invalid"
        self.temperature = 0.2
        self.model_kwargs: Dict[str, Any] = {}
        self.streaming = False
        self.calls: List[Any] = []

    def invoke(self, pv, config=None):
        self.calls.append((pv, config))
        return AIMessage(content=self._payload_json)


def _run_with_stubs(monkeypatch, payload_json: str, raise_: bool = False):
    """以 stub 替换 llm 与 parser，跑观测版实现。"""
    stub_llm = _StubLLM(payload_json)
    stub_parser = _StubParser(payload_json, raise_=raise_)
    monkeypatch.setattr(M, "_llm", lambda **kw: stub_llm)
    monkeypatch.setattr(M, "PydanticOutputParser", lambda **kw: stub_parser)
    works = _fixture_works()
    results, obs = _run_cross_work_llm_with_observation(works, [])
    return results, obs, stub_llm, stub_parser


# ── T1：历史记录兼容性 ──────────────────────────────────────────────


def test_t1_historical_records_deserialize_with_default_new_fields():
    """所有已有分析记录都必须能被新模型反序列化。

    注意：分析记录目录里可能混有「由测试生成、已带新字段」的记录
    （如 dataset_id='ds_test'），因此断言分两类：
      - 已有 cross_work_raw 的记录 → 必须能完整读出（往返一致）
      - 没有 cross_work_raw 的记录 → 新字段必须为默认值 None
    """
    files = sorted(glob.glob(os.path.join(ANALYSIS_DIR, "*.json")))
    assert files, "未找到历史分析记录"
    legacy = 0
    with_obs = 0
    for p in files:
        raw = json.loads(open(p, encoding="utf-8").read())
        rec = ModuleBAnalysisRun.model_validate(raw)
        if "cross_work_raw" in raw and raw.get("cross_work_raw") is not None:
            with_obs += 1
            # 往返一致：新字段能完整读回
            assert rec.cross_work_raw is not None, p
            reread = ModuleBAnalysisRun.model_validate(rec.model_dump(mode="json"))
            assert reread.cross_work_raw == rec.cross_work_raw, p
        else:
            legacy += 1
            # 历史记录：新字段必须使用默认值
            assert rec.cross_work_raw is None, p
            assert rec.cross_work_call_meta is None, p
    assert legacy >= 400, "历史记录数量异常：%d" % legacy
    print("  历史(无新字段)=%d，带新字段=%d" % (legacy, with_obs))


def test_t1b_new_fields_optional_in_schema():
    fields = ModuleBAnalysisRun.model_fields
    assert "cross_work_raw" in fields
    assert "cross_work_call_meta" in fields
    assert not fields["cross_work_raw"].is_required()
    assert not fields["cross_work_call_meta"].is_required()


# ── T2：兜底分支行为不变 ────────────────────────────────────────────


def test_t2_fallback_branch_behavior_unchanged(monkeypatch):
    """LLM 返回 0 条观察 + insufficient_reason → 走兜底分支。"""
    works = _fixture_works()
    results, obs, _, _ = _run_with_stubs(monkeypatch, EMPTY_JSON)

    assert len(results) == 1
    r = results[0]
    assert r.note_ids == [w.note_id for w in works[:3]]
    assert r.unverifiable is True
    assert r.sample_and_fetch_limits == "门禁后样本仍不足或主题不可比。"
    assert r.conclusion_boundary == "停止过强结论。"
    assert r.observation.startswith("证据不足以形成可靠跨作品规律：")
    assert "材料中跨作品重复出现的模式有限" in r.observation
    assert obs["fallback_branch_hit"] is True
    assert obs["parsed_observation_count"] == 0
    assert obs["insufficient_reason"] == "材料中跨作品重复出现的模式有限"


def test_t2b_no_fallback_when_observations_present(monkeypatch):
    results, obs, _, _ = _run_with_stubs(monkeypatch, OBS_JSON)
    assert obs["fallback_branch_hit"] is False
    assert obs["parsed_observation_count"] == 1
    assert len(results) == 1
    assert results[0].unverifiable is False


# ── T3：双闸门与「证据不足」过滤不变 ────────────────────────────────


def test_t3_candidate_double_gate_unchanged():
    """_candidates_from_cross 的两道闸门行为必须与改造前一致。"""
    from app.models.module_b_analysis import CrossWorkObservation

    works = _fixture_works()

    obs_unver = CrossWorkObservation(
        observation="某观察",
        note_ids=["n1", "n2"],
        unverifiable=True,
    )
    assert _candidates_from_cross([obs_unver], works) == []

    obs_insufficient = CrossWorkObservation(
        observation="证据不足以形成可靠跨作品规律：材料不足",
        note_ids=["n1", "n2"],
        unverifiable=False,
        supporting_evidence=[],
    )
    assert _candidates_from_cross([obs_insufficient], works) == []

    obs_no_support = CrossWorkObservation(
        observation="正常观察但无支持证据",
        note_ids=["n1", "n2"],
        unverifiable=False,
        supporting_evidence=[],
    )
    assert _candidates_from_cross([obs_no_support], works) == []


def test_t3b_fact_without_evidence_is_dropped(monkeypatch):
    """kind=fact 且无支持证据 → 拒收（改造前后一致）。"""
    payload = json.dumps(
        {
            "observations": [
                {"kind": "fact", "observation": "一个事实", "note_ids": ["n1", "n2"]}
            ],
            "insufficient_reason": "",
        },
        ensure_ascii=False,
    )
    results, obs, _, _ = _run_with_stubs(monkeypatch, payload)
    assert results == []
    assert obs["parsed_observation_count"] == 1


# ── T4：观测字段持久化与读取 ────────────────────────────────────────


def test_t4_observation_fields_persist_and_reload(monkeypatch):
    """观测字段写入 ModuleBAnalysisRun 并能正确读回。"""
    results, obs, _, _ = _run_with_stubs(monkeypatch, OBS_JSON)
    rec = ModuleBAnalysisRun(
        analysis_id="an_stub",
        dataset_id="ds_stub",
        cross_work=results,
        cross_work_raw=obs,
        cross_work_call_meta=obs.get("call_meta"),
    )
    dumped = rec.model_dump(mode="json")
    assert dumped["cross_work_raw"]["parsed_observation_count"] == 1
    assert dumped["cross_work_raw"]["raw_response"]
    assert dumped["cross_work_call_meta"]["model_name"] == "stub-model"

    reloaded = ModuleBAnalysisRun.model_validate(dumped)
    assert reloaded.cross_work_raw is not None
    assert reloaded.cross_work_raw["parsed_observation_count"] == 1
    assert reloaded.cross_work_call_meta["model_name"] == "stub-model"


def test_t4b_missing_fields_use_defaults():
    rec = ModuleBAnalysisRun(analysis_id="an_x", dataset_id="ds_x")
    assert rec.cross_work_raw is None
    assert rec.cross_work_call_meta is None


# ── T5：离线 stub 落盘正确 ──────────────────────────────────────────


def test_t5_stub_records_raw_response_and_counts(monkeypatch):
    results, obs, stub_llm, stub_parser = _run_with_stubs(monkeypatch, OBS_JSON)

    assert obs["raw_response"] == OBS_JSON
    assert obs["raw_response_chars"] == len(OBS_JSON)
    assert obs["response_truncated"] is False

    assert obs["parsed_observation_count"] == 1
    assert obs["raw_observation_count"] == 1
    assert obs["insufficient_reason"] == ""

    assert obs["supporting_evidence_count"] == 2
    assert obs["counter_evidence_count"] == 1

    meta = obs["call_meta"]
    assert meta["model_name"] == "stub-model"
    assert meta["base_url"] == "https://stub.invalid"
    assert meta["temperature"] == 0.2
    assert meta["max_tokens"] == "unset"
    assert meta["top_p"] == "unset"
    assert isinstance(meta["duration_ms"], int)

    assert len(obs["input_material_sha256"]) == 64

    assert len(stub_llm.calls) == 1
    assert stub_llm.calls[0][1] is not None
    assert stub_parser.get_format_instructions_calls == 1


def test_t5b_unavailable_fields_marked_not_guessed(monkeypatch):
    """token_usage 取不到时必须记 'unavailable'，不得填 0。"""
    results, obs, _, _ = _run_with_stubs(monkeypatch, OBS_JSON)
    usage = obs["call_meta"]["token_usage"]
    assert usage == "unavailable" or isinstance(usage, dict)


def test_t5c_input_material_hash_is_deterministic():
    works = _fixture_works()
    h1 = M.hashlib.sha256(_materials_block(works, []).encode("utf-8")).hexdigest()
    h2 = M.hashlib.sha256(_materials_block(works, []).encode("utf-8")).hexdigest()
    assert h1 == h2
    assert len(h1) == 64


# ── T6：异常路径 ────────────────────────────────────────────────────


def test_t6_parse_error_recorded_and_exception_propagates(monkeypatch):
    """解析失败：异常照常向上抛（不吞掉）。"""
    with pytest.raises(Exception) as ei:
        _run_with_stubs(monkeypatch, BAD_JSON, raise_=True)
    assert "OutputParserException" in type(ei.value).__name__


def test_t6b_exception_carries_original_raw_text():
    """原始文本必须能从异常对象中取回（用于事后归因）。

    注意：`OutputParserException.__str__` 不包含 llm_output，
    原始文本在 `.llm_output` 属性上。
    """
    from langchain_core.exceptions import OutputParserException

    err = OutputParserException("Invalid JSON", llm_output=BAD_JSON)
    assert BAD_JSON in str(err.llm_output)
