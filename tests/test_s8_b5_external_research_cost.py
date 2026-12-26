# -*- coding: utf-8 -*-
"""S8 批次 5 · 外部源成本优化（方案 ②）的定向契约测试。

## 覆盖的契约

| # | 契约 |
|---|---|
| 1 | `assess_and_run_for_session(run_research=False)` ⇒ **只判定、不联网** |
| 2 | 只判定模式下**不产生**新的 `external_fact_block`（保持原值） |
| 3 | 只判定模式返回 `assessed_only` 状态 + 完整的判定内容（targets/directions） |
| 4 | 只判定模式下**不**调 `run_external_research`（不联网） |
| 5 | 默认 `run_research=True` ⇒ 行为与改动前**完全一致**（仍会联网） |
| 6 | 只判定幂等：同指纹重复调用 ⇒ 命中，不重复判定 |
| 7 | `assessed_only` **不算**联网终态 ⇒ 要联网时仍会真的跑 |
| 8 | `assess_research_need` 接收 `confirmed_direction` 并写进 Prompt |
| 9 | 判定输入含用户已确认方向 ⇒ 指纹随之变化（改了方向 ⇒ 重跑判定） |
| 10 | API 层 `assess_only=True` ⇒ 走只判定；`False`/缺省 ⇒ 走完整流程 |

⚠️ **不联网**：所有用例都用 **stub LLM** ⇒ 零外部依赖、零费用。
"""

from __future__ import annotations

import json
import pathlib
import sys
import types
from typing import Any, Dict, List

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── 测试替身：假的判定结果（不调真 LLM）─────────────────────────────


def _make_assessment(decision: str = "REQUIRED", *, ok: bool = True):
    from app.models.external_facts import ResearchNeedAssessmentResult

    return ResearchNeedAssessmentResult(
        ok=ok,
        decision=decision,
        reason="测试替身",
        research_targets=(
            [
                {
                    "claim": "林黛玉送宫花的原著情节依据",
                    "priority": "high",
                    "purpose": "测试",
                }
            ]
            if decision != "SKIP"
            else []
        ),
        content_directions=(
            [{"direction": "黛玉性格争议", "purpose": "测试", "expected_value": "测试"}]
            if decision != "SKIP"
            else []
        ),
        evidence_gaps=[],
        source_preferences=[],
    )


class _StubLLM:
    """最小 LLM 替身：`invoke` 返回固定 JSON。"""

    def __init__(self, decision: str = "REQUIRED", *, ok: bool = True) -> None:
        self._decision = decision
        self._ok = ok
        self.calls = 0

    def invoke(self, prompt: str):
        self.calls += 1
        self.last_prompt = prompt
        payload = {
            "decision": self._decision,
            "reason": "测试替身",
            "content_directions": (
                []
                if self._decision == "SKIP"
                else [
                    {
                        "direction": "黛玉性格争议",
                        "purpose": "测试",
                        "expected_value": "测试",
                    }
                ]
            ),
            "research_targets": (
                []
                if self._decision == "SKIP"
                else [
                    {
                        "claim": "林黛玉送宫花的原著情节依据",
                        "priority": "high",
                        "purpose": "测试",
                    }
                ]
            ),
            "evidence_gaps": [],
            "source_preferences": [],
        }
        return types.SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))


def _session(**over) -> Dict[str, Any]:
    sess: Dict[str, Any] = {
        "research_brief": {
            "subject": "《红楼梦》林黛玉人物分析",
            "content_angle": "林黛玉的人物性格、才情、与宝玉的关系及读者争议",
            "task_goal": "为创作一篇林黛玉人物分析的小红书笔记做研究",
            "creation_goal": "为小红书读者做一篇林黛玉的人物分析笔记",
        },
        "material_refs": {"note_ids": [], "run_ids": []},
        "user_goal_raw": "我想做林黛玉人物分析",
        "intent_pack": {},
    }
    sess.update(over)
    return sess


# ── 1~7：assess_and_run_for_session 的 run_research 契约 ────────────


class _RunSpy:
    """记录 `run_external_research` 是否被调用（不真的联网）。"""

    def __init__(self) -> None:
        self.called = 0

    def __call__(self, *a, **kw):
        self.called += 1
        from app.models.external_facts import ExternalFactBlock

        return ExternalFactBlock(
            status="completed",
            content_findings=[],
            research_advice="",
            items=[],
        )


@pytest.fixture()
def spy(monkeypatch):
    import app.services.research.external_research_session as mod

    s = _RunSpy()
    monkeypatch.setattr(mod, "run_external_research", s)
    monkeypatch.setattr(mod, "generate_claims", lambda **kw: [])
    monkeypatch.setattr(mod, "external_research_enabled", lambda: True)
    return s


def test_assess_only_does_not_call_network(spy):
    """契约 1+4：只判定 ⇒ 绝不联网。"""
    from app.services.research.external_research_session import (
        assess_and_run_for_session,
    )

    out = assess_and_run_for_session(_session(), run_research=False, llm=_StubLLM())
    assert spy.called == 0, "只判定模式不得调用 run_external_research"


def test_assess_only_status_and_payload(spy):
    """契约 3：只判定 ⇒ 状态 assessed_only + 判定内容完整。"""
    from app.services.research.external_research_session import (
        STATUS_ASSESSED_ONLY,
        assess_and_run_for_session,
    )

    out = assess_and_run_for_session(_session(), run_research=False, llm=_StubLLM())
    assert out["external_research_status"] == STATUS_ASSESSED_ONLY
    a = out["external_research_assessment"]
    assert a["decision"] == "REQUIRED"
    assert a["research_targets"], "判定结果必须带 research_targets（要展示给用户）"
    assert a["content_directions"], "判定结果必须带 content_directions"
    assert a.get("assess_only") is True
    assert a.get("research_executed") is False


def test_assess_only_keeps_existing_fact_block(spy):
    """契约 2：只判定 ⇒ **不改** external_fact_block（不清、不伪造）。"""
    from app.services.research.external_research_session import (
        assess_and_run_for_session,
    )

    old = {"status": "completed", "items": [], "content_findings": []}
    out = assess_and_run_for_session(
        _session(external_fact_block=old), run_research=False, llm=_StubLLM()
    )
    assert out["external_fact_block"] == old


def test_assess_only_no_existing_block_stays_none(spy):
    """契约 2 补：没有旧块时，只判定**不得凭空造一个**。"""
    from app.services.research.external_research_session import (
        assess_and_run_for_session,
    )

    out = assess_and_run_for_session(_session(), run_research=False, llm=_StubLLM())
    assert not out["external_fact_block"]


def test_default_still_runs_network(spy):
    """契约 5：默认 `run_research=True` ⇒ 仍会联网（行为不变）。"""
    from app.services.research.external_research_session import (
        assess_and_run_for_session,
    )

    out = assess_and_run_for_session(_session(), llm=_StubLLM())
    assert spy.called == 1, "默认必须走完整流程（判定 + 联网）"
    assert out["external_research_status"] != "assessed_only"


def test_assess_only_idempotent(spy):
    """契约 6：只判定 + 同指纹重复调用 ⇒ 幂等命中（不再调 LLM）。"""
    from app.services.research.external_research_session import (
        assess_and_run_for_session,
    )

    llm = _StubLLM()
    sess = _session()
    first = assess_and_run_for_session(sess, run_research=False, llm=llm)
    assert llm.calls == 1

    sess["external_research_status"] = first["external_research_status"]
    sess["external_research_context_fingerprint"] = first[
        "external_research_context_fingerprint"
    ]
    sess["external_research_assessment"] = first["external_research_assessment"]

    second = assess_and_run_for_session(sess, run_research=False, llm=llm)
    assert llm.calls == 1, "同指纹重复只判定 ⇒ 不得再调 LLM"
    assert second["external_research_idempotent_hit"] is True
    assert spy.called == 0


def test_assessed_only_is_not_terminal_for_network(spy):
    """契约 7：只判定过 ≠ 联网过 ⇒ 要联网时仍会真的跑。"""
    from app.services.research.external_research_session import (
        STATUS_ASSESSED_ONLY,
        assess_and_run_for_session,
    )

    sess = _session()
    first = assess_and_run_for_session(sess, run_research=False, llm=_StubLLM())
    sess["external_research_status"] = first["external_research_status"]
    sess["external_research_context_fingerprint"] = first[
        "external_research_context_fingerprint"
    ]
    assert first["external_research_status"] == STATUS_ASSESSED_ONLY

    # 同一指纹，这次要联网 ⇒ 必须真的跑
    out = assess_and_run_for_session(sess, run_research=True, llm=_StubLLM())
    assert spy.called == 1, "assessed_only 不得被当成『已联网』的终态"


# ── 8~10：判定输入含 confirmed_direction ───────────────────────────


def test_confirmed_direction_reaches_prompt():
    """契约 8：confirmed_direction 必须写进判定 Prompt。"""
    from app.services.research_need_assessment import assess_research_need

    llm = _StubLLM()
    assess_research_need(
        topic="红楼梦",
        angle="泛角度",
        confirmed_direction="为黛玉正名：敏感是清醒不是作",
        llm=llm,
    )
    assert "为黛玉正名：敏感是清醒不是作" in llm.last_prompt


def test_confirmed_direction_changes_fingerprint():
    """契约 9：改了确认方向 ⇒ 指纹变 ⇒ 判定会重跑。"""
    from app.services.research.external_research_session import (
        compute_research_context_fingerprint,
    )

    s1 = _session(
        intent_pack={"confirmed_title": "为黛玉正名", "confirmed_angle": "敏感是清醒"}
    )
    s2 = _session(
        intent_pack={"confirmed_title": "另一个方向", "confirmed_angle": "别的角度"}
    )
    assert compute_research_context_fingerprint(s1) != compute_research_context_fingerprint(
        s2
    )


def test_same_direction_same_fingerprint():
    """契约 9 补：方向不变 ⇒ 指纹不变（幂等不被破坏）。"""
    from app.services.research.external_research_session import (
        compute_research_context_fingerprint,
    )

    p = {"confirmed_title": "为黛玉正名", "confirmed_angle": "敏感是清醒"}
    assert compute_research_context_fingerprint(
        _session(intent_pack=dict(p))
    ) == compute_research_context_fingerprint(_session(intent_pack=dict(p)))


def test_confirmed_direction_used_in_session_assessment(spy):
    """契约 8 补：session 路径的判定也要用上确认方向。"""
    from app.services.research.external_research_session import (
        assess_and_run_for_session,
    )

    llm = _StubLLM()
    sess = _session(
        intent_pack={
            "confirmed_title": "为黛玉正名：敏感是清醒不是作",
            "confirmed_angle": "翻案视角",
        }
    )
    assess_and_run_for_session(sess, run_research=False, llm=llm)
    assert "为黛玉正名：敏感是清醒不是作" in llm.last_prompt


# ── 10：API 层 ─────────────────────────────────────────────────────


def test_api_assess_only_flag(monkeypatch):
    """契约 10：`assess_only=True` ⇒ 后端走只判定；缺省 ⇒ 走完整流程。"""
    import app.api.routes_research_session as routes

    seen: List[bool] = []

    def _fake(session, *, force=False, llm=None, run_research=True):
        seen.append(run_research)
        return {
            "external_research_status": "assessed_only" if not run_research else "completed",
            "external_research_assessment": {"decision": "REQUIRED"},
            "external_fact_block": None,
            "external_research_updated_at": "2026-12-02T00:00:00+00:00",
            "external_research_context_fingerprint": "fp",
            "external_research_idempotent_hit": False,
            "external_research_error": None,
        }

    monkeypatch.setattr(
        routes, "assess_and_run_for_session", _fake, raising=False
    )
    # 端点内部是 `from ... import assess_and_run_for_session` ⇒ 打补丁到模块源
    import app.services.research.external_research_session as src

    monkeypatch.setattr(src, "assess_and_run_for_session", _fake)

    sess_rec = {
        "research_session_id": "s1",
        "stage": "sample_ready",
        "messages": [],
    }
    monkeypatch.setattr(routes, "_session_or_404", lambda sid: sess_rec)
    monkeypatch.setattr(
        routes.session_store, "patch_session", lambda sid, patch: sess_rec
    )

    import asyncio

    req = routes.ExternalResearchAssessRunRequest(force=False, assess_only=True)
    asyncio.run(routes.assess_and_run_external_research("s1", req))
    assert seen and seen[-1] is False, "assess_only=True ⇒ run_research 必须为 False"

    req2 = routes.ExternalResearchAssessRunRequest(force=False)
    asyncio.run(routes.assess_and_run_external_research("s1", req2))
    assert seen[-1] is True, "缺省 ⇒ run_research 必须为 True"
