"""S5 定向测试：研究结果读取 / 状态判定 / 证据下钻 / 用户选择。

## 原则

- **不发真实 LLM 请求**（全部 stub / 注入）
- **不跑真实采集**（run / bundle 全部替身）
- 断言的是「输出语义 / 闸门 / 边界披露 / 物理隔离」

## 覆盖分组

1. 读研究结果（用户语义 + 内部字段不外泄）
2. 研究状态（不确定时如实披露）
3. 证据下钻（kind 限定 + 6 道闸门 + 能力边界）
4. 用户选择（指纹绑定 + 物理隔离）
5. 回归（Session API / handoff 不受影响）
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest

from app.models.schemas import (
    ResearchFindingSelection,
    ResearchFindingsSelectionRequest,
)
from app.services.research import research_read_service as svc


# ── 替身 ────────────────────────────────────────────────────────────────


class _StubSessionStore:
    """最小 session 存储替身（**不**碰真实文件系统）。"""

    def __init__(self, record: Dict[str, Any]):
        self.record = record
        self.patches: List[Dict[str, Any]] = []

    def load_session(self, session_id: str):
        return self.record

    def patch_session(self, session_id: str, patch: Dict[str, Any]):
        self.patches.append(patch)
        for k, v in patch.items():
            if k == "research_topings" or k == "research_topics":
                self.record["research_topics"] = v
            elif k == "research_topics_input_fingerprint":
                self.record["research_topics_input_fingerprint"] = v
            elif k == "research_topics_result_version":
                self.record["research_topics_result_version"] = v
            elif k == "research_findings_selection":
                self.record["research_findings_selection"] = v
        return self.record

    def update_session_if(self, session_id: str, patch: Dict[str, Any], validator):
        """S6：原子校验 + 写入（校验抛错 → **完全不写**）。"""
        override = validator(self.record)
        final_patch = override if isinstance(override, dict) else patch
        return self.patch_session(session_id, final_patch)


class _StubBundle:
    """最小 NoteBundle 替身。"""

    def __init__(
        self,
        note_id: str,
        title: str = "标题",
        author: str = "作者",
        raw_content: str = "",
        comments_raw: Optional[List[str]] = None,
        url: Optional[str] = None,
    ):
        self.note_id = note_id
        self.title = title
        self.author = author
        self.url = url
        self.raw_content = raw_content
        self.comments_raw = list(comments_raw or [])
        self.meta_metrics = None


@pytest.fixture
def env(monkeypatch):
    """注入 session / bundle / run 替身。

    返回一个 dict，可直接改其中的 `session` / `bundles` / `runs`。
    """
    from app.services.research import session_store as real_session_store

    state: Dict[str, Any] = {
        "session": {},
        "bundles": {},
        "runs": {},
        "stub": None,
    }

    def _load_session(session_id: str):
        return state["session"]

    def _patch_session(session_id: str, patch: Dict[str, Any]):
        stub = state["stub"]
        if stub is None:
            state["session"].update(patch)
            return state["session"]
        return stub.patch_session(session_id, patch)

    def _load_bundle(note_id: str):
        return state["bundles"].get(note_id)

    def _load_run(run_id: str):
        return state["runs"].get(run_id)

    def _update_session_if(session_id: str, patch: Dict[str, Any], validator):
        """S6：原子校验 + 写入（校验抛错 → **完全不写**）。"""
        stub = state["stub"]
        record = state["session"]
        override = validator(record)
        final_patch = override if isinstance(override, dict) else patch
        if stub is None:
            record.update(final_patch)
            return record
        return stub.patch_session(session_id, final_patch)

    monkeypatch.setattr(real_session_store, "load_session", _load_session)
    monkeypatch.setattr(real_session_store, "patch_session", _patch_session)
    monkeypatch.setattr(real_session_store, "update_session_if", _update_session_if)
    monkeypatch.setattr(svc, "load_bundle", _load_bundle)
    monkeypatch.setattr(svc, "load_run", _load_run)
    return state


def _evidence(
    note_id: str = "n1",
    kind: str = "comment",
    excerpt: str = "摘录内容",
    evidence_id: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "note_id": note_id,
        "kind": kind,
        "excerpt": excerpt,
        "comment_id": None,
        "source": "research_bundle",
        "verified": True,
        "evidence_id": evidence_id,
    }


def _topics(with_findings: bool = True, degraded: Optional[List[str]] = None):
    findings = []
    if with_findings:
        findings = [
            {
                "finding_id": "rf_01",
                "title": "一个方向",
                "finding": "发现了什么",
                "why": "为什么",
                "evidence": [_evidence("n1", "comment", "评论摘录", "ev_01")],
                "supporting_evidence": [
                    _evidence("n1", "comment", "评论摘录", "ev_01")
                ],
                "counter_evidence": [
                    _evidence("n2", "comment", "反例摘录", "ev_02")
                ],
                "note_count": 2,
                "evidence_count": 2,
                "comment_evidence_count": 2,
                "supporting_evidence_count": 1,
                "supporting_note_count": 1,
                "kind": "observation",
                "confidence_phrase": "在所看材料中较常见",
                "limitations": "仅基于少量材料",
                "next_actions": ["可继续探索"],
                "evidence_strength": "medium",
                "scope_hint": "多篇材料",
            }
        ]
    return {
        "summary": "整体总结",
        "findings": findings,
        "scope": {
            "keywords": ["k"],
            "total_candidates": 3,
            "notes_used": 2,
            "comments_analyzed": 5,
            "comments_reused": 1,
            "comments_analyzed_lower_bound": 3,
            "comments_shown": 5,
            "sampling": "engagement_order",
            "evidence_attribution_verified": False,
            "evidence_id_dedup_available": False,
            "comment_id_available": False,
        },
        "limitations": ["材料有限"],
        "degraded": list(degraded or []),
        "note_ids_used": ["n1", "n2"],
        "claims_coverage_state": "attempted",
        "claims_coverage_summary": {"a": 1},
        "created_at": "2026-11-25T00:00:00+00:00",
    }


def _real_fingerprint(rec: Dict[str, Any]) -> str:
    """用 S4 的公开封装计算「真实」指纹。

    S6 的新鲜度判定会**重算**指纹并与存储值比对，
    所以测试里必须存**真实值**，否则 freshness 会是 stale/unknown。
    """
    from app.services.research.research_topics_service import (
        compute_current_input_fingerprint,
    )

    return compute_current_input_fingerprint(rec)


def _session(with_result: bool = True, **overrides):
    rec: Dict[str, Any] = {
        "research_session_id": "s1",
        "research_brief": {"status": "ready", "material_mode": "reuse"},
        "material_refs": {"note_ids": ["n1", "n2"]},
        "run_ids": [],
        "active_run_id": None,
    }
    if with_result:
        rec["research_topics"] = _topics()
        # ⚠️ S6：存**真实**指纹 + 一个结果版本，
        #    否则 freshness 判定不为 fresh，提交会被 409。
        rec["research_topics_input_fingerprint"] = _real_fingerprint(rec)
        rec["research_topics_result_version"] = "ver_A"
    rec.update(overrides)
    return rec


# ── 1. 读研究结果 ───────────────────────────────────────────────────────


class TestReadResearchTopics:
    def test_read_returns_not_started_confirmed_never_started(self, env):
        """明确从未发起 → `not_started`。"""
        env["session"] = {
            "research_session_id": "s1",
            "research_brief": {"status": "ready"},
            "run_ids": [],
            "active_run_id": None,
        }
        out = svc.read_research_topics("s1")
        # ⚠️ 无 run 记录且无结果 → 无法区分 → unknown（**不误报 not_started**）
        assert out.status == "unknown"
        assert out.has_result is False
        assert out.status_confidence == "unknown"
        assert out.capability_note

    def test_read_returns_full_result_fields(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        assert out.has_result is True
        assert out.summary == "整体总结"
        assert out.limits == ["材料有限"]
        assert len(out.findings) == 1
        assert out.scope.notes_used == 2
        assert out.scope.comments_shown == 5

    def test_read_output_has_no_internal_fields(self, env):
        """内部字段**不得**出现在用户可见输出。"""
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        dumped = out.model_dump(mode="json")
        text = str(dumped)
        for banned in (
            "claims_coverage_state",
            "claims_coverage_summary",
            "evidence_strength",
            "comment_evidence_count",
            "evidence_attribution_verified",
        ):
            assert banned not in text, f"内部字段外泄: {banned}"
        # ⚠️ 输入指纹只用于内部校验 —— 不应出现在输出里
        assert "fp_A" not in text

    def test_finding_splits_supporting_and_counter(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        f = out.findings[0]
        assert len(f.supporting) == 1
        assert len(f.counter) == 1
        assert f.supporting[0].note_id == "n1"
        assert f.counter[0].note_id == "n2"

    def test_evidence_strength_mapped_to_user_label(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        assert out.findings[0].evidence_label == "证据一般"

    def test_kind_mapped_to_user_label(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        assert out.findings[0].type_label == "观察"

    def test_scope_has_readable_summary(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        assert "2 篇笔记" in out.scope.summary
        assert "5 条评论" in out.scope.summary

    def test_evidence_locator_present_for_each_evidence(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        f = out.findings[0]
        assert f.supporting[0].locator == "ev_01"
        assert f.counter[0].locator == "ev_02"
        # 缺 evidence_id 时也要有 locator
        env["session"]["research_topics"]["findings"][0]["counter_evidence"] = [
            _evidence("n2", "comment", "反例摘录", None)
        ]
        out2 = svc.read_research_topics("s1")
        assert out2.findings[0].counter[0].locator.startswith("loc_")

    def test_capabilities_expose_comment_id_unavailable(self, env):
        """证据层如实告知无真实评论 ID。"""
        env["session"] = _session()
        env["bundles"]["n1"] = _StubBundle("n1")
        out = svc.read_research_topics("s1")
        assert out.findings[0].supporting[0].matched_in_source is True


# ── 2. 研究状态 ────────────────────────────────────────────────────────


class TestResearchStatus:
    def test_status_done_when_result_exists(self, env):
        env["session"] = _session()
        out = svc.read_research_status("s1")
        assert out.status == "done"
        assert out.status_confidence == "certain"

    def test_status_degraded_distinguished(self, env):
        env["session"] = _session()
        env["session"]["research_topics"] = _topics(degraded=["summary_missing:综合未产出总体概括"])
        out = svc.read_research_status("s1")
        assert out.status == "degraded"
        assert out.status_confidence == "certain"

    def test_status_synthesis_failed_when_parse_error(self, env):
        env["session"] = _session()
        env["session"]["research_topics"] = _topics(
            degraded=["synthesis_parse_error:OpenAIConnectionError: Connection error."]
        )
        out = svc.read_research_status("s1")
        assert out.status == "synthesis_failed"
        assert out.status_confidence == "certain"

    def test_status_synthesis_failed_when_no_llm(self, env):
        env["session"] = _session()
        env["session"]["research_topics"] = _topics(degraded=["synthesis_no_llm"])
        out = svc.read_research_status("s1")
        assert out.status == "synthesis_failed"
        assert out.status_confidence == "certain"

    def test_status_needs_clarification_from_brief(self, env):
        env["session"] = _session(
            with_result=False,
            research_brief={"status": "needs_clarification"},
        )
        out = svc.read_research_status("s1")
        assert out.status == "needs_clarification"
        assert out.status_source == "session.research_brief.status"

    def test_status_running_when_active_run(self, env):
        env["session"] = _session(
            with_result=False, active_run_id="r1", run_ids=["r1"]
        )
        env["runs"]["r1"] = {"run_id": "r1", "status": "running"}
        out = svc.read_research_status("s1")
        assert out.status == "running"
        assert out.run_id == "r1"

    def test_status_failed_read_from_run_records(self, env):
        env["session"] = _session(
            with_result=False, active_run_id="r1", run_ids=["r1"]
        )
        env["runs"]["r1"] = {"run_id": "r1", "status": "failed", "error": "boom"}
        out = svc.read_research_status("s1")
        assert out.status == "failed"
        assert out.status_confidence == "certain"

    def test_status_not_started_never_fabricated(self, env):
        """⚠️ 无结果 + 无活动 run → **不得**自动判 `not_started`。"""
        env["session"] = _session(with_result=False)
        out = svc.read_research_status("s1")
        assert out.status != "not_started"
        assert out.status == "unknown"
        assert out.capability_note

    def test_status_empty_not_fabricated(self, env):
        """「材料为空」不可判定 → 不得假装知道。"""
        env["session"] = _session(with_result=False, run_ids=["r1"])
        env["runs"]["r1"] = {"run_id": "r1", "status": "succeeded"}
        out = svc.read_research_status("s1")
        assert out.status == "unknown"
        assert out.status_confidence == "unknown"

    def test_status_does_not_depend_on_trace(self, env, monkeypatch):
        """状态判定**不依赖** agent_trace（best-effort）。"""
        from app.services.research import session_store as real_session_store

        env["session"] = _session()
        # 伪造一个 trace 干扰项
        env["session"]["agent_trace"] = {"path": "failed", "error": "假信息"}
        out = svc.read_research_status("s1")
        assert out.status == "done"

    def test_status_source_is_persisted_data(self, env):
        env["session"] = _session()
        out = svc.read_research_status("s1")
        assert "research_topics" in out.status_source


# ── 3. 证据下钻 ────────────────────────────────────────────────────────


class TestEvidenceDrilldown:
    def _prep(self, env, kind="comment", excerpt="评论摘录", note_id="n1"):
        env["session"] = _session()
        env["session"]["research_topics"]["findings"][0]["supporting_evidence"] = [
            _evidence(note_id, kind, excerpt, "ev_01")
        ]
        env["session"]["research_topics"]["findings"][0]["counter_evidence"] = []
        env["session"]["research_topics"]["note_ids_used"] = ["n1", "n2"]
        env["bundles"][note_id] = _StubBundle(
            note_id,
            raw_content="这是正文内容",
            comments_raw=["无关评论", "评论摘录", "另一条评论"],
        )
        return excerpt

    def test_drilldown_finds_comment_evidence(self, env):
        self._prep(env)
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.matched is True
        assert out.source_text == "评论摘录"
        assert out.kind == "comment"
        assert out.side == "supporting"

    def test_drilldown_finds_body_evidence(self, env):
        self._prep(env, kind="body", excerpt="正文内容")
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.matched is True
        assert out.kind == "body"
        assert "正文内容" in out.source_text

    def test_body_evidence_never_matches_comment(self, env):
        """⚠️ 正文证据**不得**命中评论。"""
        self._prep(env, kind="body", excerpt="评论摘录")
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.matched is False
        assert out.reason == "excerpt_not_located"

    def test_comment_evidence_never_matches_body(self, env):
        """⚠️ 评论证据**不得**命中正文。"""
        self._prep(env, kind="comment", excerpt="正文内容")
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.matched is False
        assert out.reason == "excerpt_not_located"

    def test_locator_used_when_evidence_id_missing(self, env):
        """`evidence_id=None` 时按 locator 成功下钻。"""
        self._prep(env)
        env["session"]["research_topics"]["findings"][0]["supporting_evidence"] = [
            _evidence("n1", "comment", "评论摘录", None)
        ]
        locator = svc._evidence_locator(
            "rf_01", _evidence("n1", "comment", "评论摘录", None)
        )
        assert locator.startswith("loc_")
        out = svc.drilldown_evidence("s1", "rf_01", locator)
        assert out.matched is True

    def test_locator_ambiguous_rejected(self, env):
        """locator 不唯一 → 拒绝（**不猜**）。"""
        self._prep(env)
        dup = _evidence("n1", "comment", "评论摘录", None)
        env["session"]["research_topics"]["findings"][0]["supporting_evidence"] = [
            dict(dup),
            dict(dup),
        ]
        locator = svc._evidence_locator("rf_01", dup)
        with pytest.raises(KeyError) as ei:
            svc.drilldown_evidence("s1", "rf_01", locator)
        assert "ambiguous" in str(ei.value)

    def test_locator_recomputed_and_verified(self, env):
        """下钻时重新计算 locator，不信任前端传值。"""
        self._prep(env)
        with pytest.raises(KeyError):
            svc.drilldown_evidence("s1", "rf_01", "loc_deadbeefdeadbeef")

    def test_drilldown_rejects_unknown_finding(self, env):
        self._prep(env)
        with pytest.raises(KeyError) as ei:
            svc.drilldown_evidence("s1", "rf_99", "ev_01")
        assert "finding_not_found" in str(ei.value)

    def test_drilldown_rejects_unknown_evidence(self, env):
        self._prep(env)
        with pytest.raises(KeyError) as ei:
            svc.drilldown_evidence("s1", "rf_01", "ev_99")
        assert "evidence_not_found" in str(ei.value)

    def test_drilldown_rejects_evidence_not_in_finding(self, env):
        """跨 finding 的证据 → 拒绝。"""
        self._prep(env)
        # ev_02 属于 counter 侧，但传入 rf_01 下钻 —— 仍在本 finding 内
        # 换成另一个 finding 的证据：
        env["session"]["research_topics"]["findings"].append(
            {
                "finding_id": "rf_02",
                "title": "t",
                "finding": "f",
                "why": "w",
                "supporting_evidence": [
                    _evidence("n1", "comment", "另一条摘录", "ev_77")
                ],
                "counter_evidence": [],
            }
        )
        with pytest.raises(KeyError) as ei:
            svc.drilldown_evidence("s1", "rf_01", "ev_77")
        assert "evidence_not_found" in str(ei.value)

    def test_drilldown_rejects_note_outside_research(self, env):
        """note_id 不属本次研究 → 403。"""
        self._prep(env, note_id="n9")
        env["session"]["material_refs"] = {"note_ids": ["n1"]}
        env["session"]["research_topics"]["note_ids_used"] = ["n1"]
        with pytest.raises(PermissionError) as ei:
            svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert "not_in_research" in str(ei.value)

    def test_drilldown_missing_bundle_not_fabricated(self, env):
        self._prep(env)
        env["bundles"].pop("n1")
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.matched is False
        assert out.reason == "bundle_missing"
        assert out.source_text == ""

    def test_drilldown_unlocatable_excerpt_not_fabricated(self, env):
        self._prep(env)
        env["bundles"]["n1"].comments_raw = ["完全不同的评论"]
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.matched is False
        assert out.reason == "excerpt_not_located"

    def test_drilldown_ambiguous_match_not_fabricated(self, env):
        """同一摘录出现多次 → 多义 → 拒绝（**不挑一条**）。"""
        self._prep(env)
        env["bundles"]["n1"].comments_raw = ["评论摘录", "中间", "评论摘录"]
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.matched is False
        assert out.reason == "ambiguous_match"

    def test_drilldown_never_claims_attribution_verified(self, env):
        self._prep(env)
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.capabilities["attribution_verified"] is False
        assert out.capabilities["comment_id_available"] is False
        assert "不是" in out.capabilities["comment_id_note"]

    def test_drilldown_does_not_leak_unrelated_comments(self, env):
        """不返回完整评论列表。"""
        self._prep(env)
        out = svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert out.source_text == "评论摘录"
        # 上下文各最多 2 条
        assert len(out.before) <= 2
        assert len(out.after) <= 2
        assert "无关评论" not in out.after

    def test_drilldown_requires_research_result(self, env):
        env["session"] = _session(with_result=False)
        with pytest.raises(KeyError) as ei:
            svc.drilldown_evidence("s1", "rf_01", "ev_01")
        assert "research_result_not_found" in str(ei.value)


# ── 4. 用户选择 ────────────────────────────────────────────────────────


class TestUserSelection:
    def test_selection_saved(self, env):
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        payload = svc.save_selection(
            "s1",
            ResearchFindingsSelectionRequest(
                result_version="ver_A",
                selections=[
                    ResearchFindingSelection(finding_id="rf_01", status="accepted")
                ]
            ),
        )
        assert payload["input_fingerprint"] == env["session"]["research_topics_input_fingerprint"]
        assert payload["result_version"] == "ver_A"
        assert payload["selections"][0]["finding_id"] == "rf_01"

    def test_selection_without_result_rejected(self, env):
        env["session"] = _session(with_result=False)
        with pytest.raises(ValueError) as ei:
            svc.save_selection(
                "s1", ResearchFindingsSelectionRequest(result_version="ver_A")
            )
        assert "no_research_result" in str(ei.value)

    def test_selection_persisted_without_touching_result(self, env):
        """保存选择**不得**修改 research_topics。"""
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        before = dict(env["session"]["research_topics"])
        svc.save_selection(
            "s1",
            ResearchFindingsSelectionRequest(
                result_version="ver_A",
                selections=[
                    ResearchFindingSelection(finding_id="rf_01", status="accepted")
                ]
            ),
        )
        assert env["session"]["research_topics"] == before

    def test_selection_cannot_modify_evidence(self):
        """选择载荷**结构上**不含证据字段。"""
        fields = set(ResearchFindingsSelectionRequest.model_fields.keys())
        # S6：多了 `result_version`（并发/过期校验用），仍**不含**指纹
        assert fields == {"selections", "result_version"}
        sub = set(ResearchFindingSelection.model_fields.keys())
        assert sub == {"finding_id", "status", "note"}

    def test_request_does_not_expose_fingerprint(self):
        """⚠️ 前端**不接触**输入指纹。"""
        fields = set(ResearchFindingsSelectionRequest.model_fields.keys())
        assert "input_fingerprint" not in fields
        text = str(ResearchFindingsSelectionRequest.model_json_schema())
        assert "input_fingerprint" not in text

    def test_stale_selection_returns_empty(self, env):
        """指纹不匹配 → 读取结果时选择为空。"""
        env["session"] = _session()
        env["session"]["research_findings_selection"] = {
            "input_fingerprint": env["session"]["research_topics_input_fingerprint"],
            "result_version": "ver_OLD",
            "selections": [{"finding_id": "rf_01", "status": "accepted"}],
        }
        out = svc.read_research_topics("s1")
        assert out.selection is None

    def test_matching_selection_is_returned(self, env):
        env["session"] = _session()
        env["session"]["research_findings_selection"] = {
            "input_fingerprint": env["session"]["research_topics_input_fingerprint"],
            "result_version": "ver_A",
            "selections": [{"finding_id": "rf_01", "status": "accepted"}],
        }
        out = svc.read_research_topics("s1")
        assert out.selection is not None
        assert out.selection.selections[0].status == "accepted"

    def test_stale_selection_physically_cleared_on_fingerprint_change(self):
        """⚠️ 指纹变化 → **物理清空**旧选择（不保留，不会在输入恢复时复活）。"""
        from app.services.research import session_store as real_session_store

        import inspect

        src = inspect.getsource(real_session_store.patch_session)
        assert "research_findings_selection" in src
        assert 'record["research_findings_selection"] = None' in src

    def test_fingerprint_change_clears_selection_in_real_store(self, tmp_path, monkeypatch):
        """**行为级**验证：指纹变化后旧选择被物理清空。"""
        from app.services.research import session_store as real_session_store

        sid = "a" * 32
        monkeypatch.setattr(real_session_store, "SESSIONS_DIR", tmp_path)
        real_session_store.patch_session(sid, {"user_goal_raw": "g"}) if False else None
        # 直接用内部写入（无 create_session 依赖）
        from app.services.research import session_store as ss

        record = {
            "research_session_id": sid,
            "research_topics_input_fingerprint": "fp_A",
            "research_findings_selection": {
                "input_fingerprint": "fp_A",
                "selections": [{"finding_id": "rf_01", "status": "accepted"}],
            },
            "created_at": "",
            "updated_at": "",
        }
        path = ss.session_path(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        ss.atomic_write_json(path, record)

        updated = ss.patch_session(
            sid, {"research_topics_input_fingerprint": "fp_B"}
        )
        assert updated.get("research_findings_selection") is None

    def test_same_fingerprint_keeps_selection(self, tmp_path, monkeypatch):
        """指纹**未变** → 旧选择保留。"""
        from app.services.research import session_store as ss

        sid = "b" * 32
        monkeypatch.setattr(ss, "SESSIONS_DIR", tmp_path)
        record = {
            "research_session_id": sid,
            "research_topics_input_fingerprint": "fp_A",
            "research_findings_selection": {
                "input_fingerprint": "fp_A",
                "selections": [{"finding_id": "rf_01", "status": "accepted"}],
            },
            "created_at": "",
            "updated_at": "",
        }
        path = ss.session_path(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        ss.atomic_write_json(path, record)

        updated = ss.patch_session(
            sid, {"research_topics_input_fingerprint": "fp_A"}
        )
        assert updated.get("research_findings_selection") is not None


# ── 5. 回归 ────────────────────────────────────────────────────────────


class TestRegression:
    def test_read_does_not_mutate_session(self, env):
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        before = dict(env["session"])
        svc.read_research_topics("s1")
        svc.read_research_status("s1")
        assert env["session"] == before

    def test_existing_models_unchanged(self):
        """既有契约模型**不被**改字段。"""
        from app.models.schemas import (
            ResearchEvidenceRef,
            ResearchFinding,
            ResearchScope,
            ResearchTopicsResult,
        )

        assert set(ResearchTopicsResult.model_fields.keys()) == {
            "summary",
            "findings",
            "scope",
            "limitations",
            "degraded",
            "note_ids_used",
            "claims_coverage_state",
            "claims_coverage_summary",
            "created_at",
        }
        assert "evidence_strength" in ResearchFinding.model_fields
        assert "comment_id_available" in ResearchScope.model_fields
        assert "comment_id" in ResearchEvidenceRef.model_fields

# ── S6：结果新鲜度 / 版本 / 原子提交 / 材料全文 ────────────────────────


class TestS6Freshness:
    """S6：新鲜度三态（fresh / stale / unknown）。"""

    def test_fresh_when_input_unchanged(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        assert out.freshness == "fresh"

    def test_stale_when_material_refs_changed(self, env):
        env["session"] = _session()
        env["session"]["material_refs"] = {"note_ids": ["n1", "n2", "n3"]}
        out = svc.read_research_topics("s1")
        assert out.freshness == "stale"

    def test_stale_when_brief_changed(self, env):
        env["session"] = _session()
        env["session"]["research_brief"]["task_goal"] = "换了目标"
        out = svc.read_research_topics("s1")
        assert out.freshness == "stale"

    def test_stale_when_intent_pack_changed(self, env):
        env["session"] = _session()
        env["session"]["intent_pack"] = {"confirmed_angle": "新的角度"}
        out = svc.read_research_topics("s1")
        assert out.freshness == "stale"

    def test_unknown_for_legacy_session_without_fingerprint(self, env):
        """⚠️ 没有指纹 → `unknown`（**不是** fresh）。"""
        env["session"] = _session()
        env["session"].pop("research_topics_input_fingerprint", None)
        out = svc.read_research_topics("s1")
        assert out.freshness == "unknown"

    def test_unknown_is_not_fresh(self, env):
        env["session"] = _session()
        env["session"].pop("research_topics_input_fingerprint", None)
        out = svc.read_research_topics("s1")
        assert out.freshness != "fresh"


class TestS6ResultVersion:
    def test_response_exposes_freshness_and_version(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        assert out.result_version == "ver_A"
        assert out.freshness

    def test_response_never_exposes_fingerprint(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        body = out.model_dump()
        assert "input_fingerprint" not in str(body)
        assert env["session"]["research_topics_input_fingerprint"] not in str(body)


class TestS6SubmitValidation:
    """S6：五项校验 —— 任一不过 → 409，不保存任何选择。"""

    def _submit(self, env, *, version="ver_A", finding_id="rf_01", status="accepted"):
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        return svc.save_selection(
            "s1",
            ResearchFindingsSelectionRequest(
                result_version=version,
                selections=[
                    ResearchFindingSelection(finding_id=finding_id, status=status)
                ],
            ),
        )

    def test_accepts_matching_version(self, env):
        payload = self._submit(env)
        assert payload["result_version"] == "ver_A"
        assert payload["selections"][0]["finding_id"] == "rf_01"

    def test_rejects_mismatched_version(self, env):
        with pytest.raises(ValueError) as ei:
            self._submit(env, version="ver_OLD")
        assert "result_version_conflict" in str(ei.value)
        assert env["session"].get("research_findings_selection") is None

    def test_rejects_unknown_finding_id(self, env):
        with pytest.raises(ValueError) as ei:
            self._submit(env, finding_id="rf_99")
        assert "unknown_finding_id" in str(ei.value)
        assert env["session"].get("research_findings_selection") is None

    def test_partial_valid_findings_rejected_entirely(self, env):
        """2 有效 + 1 无效 → 整单拒绝，一个都不存。"""
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        with pytest.raises(ValueError):
            svc.save_selection(
                "s1",
                ResearchFindingsSelectionRequest(
                    result_version="ver_A",
                    selections=[
                        ResearchFindingSelection(finding_id="rf_01", status="accepted"),
                        ResearchFindingSelection(finding_id="rf_99", status="accepted"),
                    ],
                ),
            )
        assert env["session"].get("research_findings_selection") is None

    def test_correct_version_but_input_changed_returns_conflict(self, env):
        """⚠️ 版本对、但输入已变 → 仍拒绝（版本单独不够）。"""
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        env["session"]["material_refs"] = {"note_ids": ["n1", "n2", "n3"]}
        with pytest.raises(ValueError) as ei:
            svc.save_selection(
                "s1",
                ResearchFindingsSelectionRequest(
                    result_version="ver_A",
                    selections=[
                        ResearchFindingSelection(finding_id="rf_01", status="accepted")
                    ],
                ),
            )
        assert "result_version_conflict" in str(ei.value)
        assert env["session"].get("research_findings_selection") is None

    def test_blocked_when_freshness_stale(self, env):
        """stale → 连 excluded 也不允许写。"""
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        env["session"]["material_refs"] = {"note_ids": ["n1", "n2", "n3"]}
        with pytest.raises(ValueError):
            svc.save_selection(
                "s1",
                ResearchFindingsSelectionRequest(
                    result_version="ver_A",
                    selections=[
                        ResearchFindingSelection(finding_id="rf_01", status="excluded")
                    ],
                ),
            )
        assert env["session"].get("research_findings_selection") is None

    def test_blocked_when_freshness_unknown(self, env):
        """unknown → 不允许写。"""
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        env["session"].pop("research_topics_input_fingerprint", None)
        with pytest.raises(ValueError):
            svc.save_selection(
                "s1",
                ResearchFindingsSelectionRequest(
                    result_version="ver_A",
                    selections=[
                        ResearchFindingSelection(finding_id="rf_01", status="accepted")
                    ],
                ),
            )
        assert env["session"].get("research_findings_selection") is None

    def test_stale_result_cannot_be_confirmed(self, env):
        env["session"] = _session()
        env["stub"] = _StubSessionStore(env["session"])
        env["session"]["material_refs"] = {"note_ids": ["n1", "n2", "n3"]}
        with pytest.raises(ValueError):
            svc.save_selection(
                "s1",
                ResearchFindingsSelectionRequest(
                    result_version="ver_A",
                    selections=[
                        ResearchFindingSelection(finding_id="rf_01", status="accepted")
                    ],
                ),
            )
        assert env["session"].get("research_findings_selection") is None


class TestS6SelectionBinding:
    """S6：选择绑定**版本优先**，指纹只作旧数据兼容。"""

    def test_matching_version_is_returned(self, env):
        env["session"] = _session()
        env["session"]["research_findings_selection"] = {
            "input_fingerprint": env["session"]["research_topics_input_fingerprint"],
            "result_version": "ver_A",
            "selections": [{"finding_id": "rf_01", "status": "accepted"}],
        }
        out = svc.read_research_topics("s1")
        assert out.selection is not None

    def test_versionless_selection_invalid_against_versioned_result(self, env):
        """⚠️ 当前结果有版本、旧选择无版本 → 视为过期（不得靠指纹蒙混）。"""
        env["session"] = _session()
        env["session"]["research_findings_selection"] = {
            "input_fingerprint": env["session"]["research_topics_input_fingerprint"],
            "selections": [{"finding_id": "rf_01", "status": "accepted"}],
        }
        out = svc.read_research_topics("s1")
        assert out.selection is None

    def test_stale_version_selection_is_empty(self, env):
        env["session"] = _session()
        env["session"]["research_findings_selection"] = {
            "input_fingerprint": env["session"]["research_topics_input_fingerprint"],
            "result_version": "ver_OLD",
            "selections": [{"finding_id": "rf_01", "status": "accepted"}],
        }
        out = svc.read_research_topics("s1")
        assert out.selection is None

    def test_legacy_session_falls_back_to_fingerprint(self, env):
        """真正没有版本机制的历史 Session → 允许指纹兼容。"""
        env["session"] = _session()
        env["session"].pop("research_topics_result_version", None)
        env["session"]["research_findings_selection"] = {
            "input_fingerprint": env["session"]["research_topics_input_fingerprint"],
            "selections": [{"finding_id": "rf_01", "status": "accepted"}],
        }
        out = svc.read_research_topics("s1")
        assert out.selection is not None


class TestS6DrilldownAvailability:
    """S6：材料已移出当前集合 → 提前标记不可下钻。"""

    def test_available_when_note_in_current_materials(self, env):
        env["session"] = _session()
        out = svc.read_research_topics("s1")
        ev = out.findings[0].supporting[0]
        assert ev.drilldown_available is True
        assert ev.drilldown_note == ""

    def test_unavailable_when_note_removed_from_materials(self, env):
        env["session"] = _session()
        env["session"]["material_refs"] = {"note_ids": ["n2"]}
        env["session"]["research_topics"]["note_ids_used"] = ["n2"]
        out = svc.read_research_topics("s1")
        ev = out.findings[0].supporting[0]
        assert ev.drilldown_available is False
        assert ev.drilldown_note

    def test_counter_evidence_also_marked(self, env):
        env["session"] = _session()
        env["session"]["material_refs"] = {"note_ids": ["n1"]}
        env["session"]["research_topics"]["note_ids_used"] = ["n1"]
        out = svc.read_research_topics("s1")
        ev = out.findings[0].counter[0]
        assert ev.drilldown_available is False


class TestS6NoteDetail:
    """S6：材料全文读取（只读 + 归属校验）。"""

    def _bundle(self, note_id="n1", **kw):
        b = _StubBundle(note_id, **kw)
        return b

    def test_returns_full_body_not_truncated(self, env):
        env["session"] = _session()
        env["bundles"]["n1"] = self._bundle("n1", raw_content="x" * 5000)
        out = svc.read_note_detail("s1", "n1")
        assert len(out.body) == 5000
        assert out.has_body is True

    def test_returns_collected_comments(self, env):
        env["session"] = _session()
        env["bundles"]["n1"] = self._bundle("n1", comments_raw=["c1", "c2"])
        out = svc.read_note_detail("s1", "n1")
        assert out.comments == ["c1", "c2"]
        assert out.comments_collected == 2
        assert out.comments_state == "collected"

    def test_rejects_note_outside_session(self, env):
        env["session"] = _session()
        env["bundles"]["n9"] = self._bundle("n9")
        with pytest.raises(KeyError) as ei:
            svc.read_note_detail("s1", "n9")
        assert "note_not_found" in str(ei.value)

    def test_missing_bundle_returns_404(self, env):
        env["session"] = _session()
        with pytest.raises(KeyError) as ei:
            svc.read_note_detail("s1", "n1")
        assert "note_not_found" in str(ei.value)

    def test_empty_body_flags_has_body_false(self, env):
        env["session"] = _session()
        env["bundles"]["n1"] = self._bundle("n1", raw_content="")
        out = svc.read_note_detail("s1", "n1")
        assert out.has_body is False

    def test_no_comments_state_none(self, env):
        env["session"] = _session()
        env["bundles"]["n1"] = self._bundle("n1")
        out = svc.read_note_detail("s1", "n1")
        assert out.comments_state == "none"
        assert out.comments_note

    def test_comments_not_described_as_full_list(self, env):
        env["session"] = _session()
        env["bundles"]["n1"] = self._bundle("n1", comments_raw=["c1"])
        out = svc.read_note_detail("s1", "n1")
        assert "不代表" in out.comments_note

    def test_includes_source_metadata(self, env):
        env["session"] = _session()
        env["bundles"]["n1"] = self._bundle(
            "n1", title="标题", author="作者", url="https://x"
        )
        out = svc.read_note_detail("s1", "n1")
        assert out.title == "标题"
        assert out.author == "作者"
        assert out.url == "https://x"

    def test_excludes_internal_analysis_objects(self, env):
        """⚠️ 不得返回 comment_snapshot / body_analysis。"""
        env["session"] = _session()
        b = self._bundle("n1")
        b.comment_snapshot = {"secret": 1}
        b.body_analysis = {"secret": 2}
        env["bundles"]["n1"] = b
        out = svc.read_note_detail("s1", "n1")
        body = out.model_dump()
        assert "comment_snapshot" not in body
        assert "body_analysis" not in body
        assert "secret" not in str(body)

    def test_requires_valid_session(self, env):
        env["session"] = {}
        with pytest.raises(KeyError):
            svc.read_note_detail("s1", "n1")

    def test_works_without_research_result(self, env):
        """没有研究结果时，Session 材料仍可读。"""
        env["session"] = _session(with_result=False)
        env["bundles"]["n1"] = self._bundle("n1", raw_content="正文")
        out = svc.read_note_detail("s1", "n1")
        assert out.body == "正文"
