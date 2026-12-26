# -*- coding: utf-8 -*-
"""M12：外部研究预算与抓取优先级。"""

from __future__ import annotations

import json

import pytest

from app.services.external_research_service import (
    FETCH_FAIL_LIMIT,
    BudgetExceeded,
    EvidenceCollector,
    ResearchBudget,
    _build_tools,
)


def _tool_by_name(tools, name: str):
    for t in tools:
        if getattr(t, "name", None) == name:
            return t
    raise AssertionError(f"tool {name!r} not found")


def _readable_body() -> str:
    return ("可读正文段落。" * 8)  # > READABLE_MIN_CHARS


# ── ResearchBudget 字段 / refund / snapshot ───────────────────────────
def test_m12_snapshot_includes_request_success_failure_fields():
    b = ResearchBudget(web_fetch_limit=3, valid_target_ids=("d1",))
    snap = b.snapshot()
    assert snap["fetch_requests"] == 0
    assert snap["fetch_successes"] == 0
    assert snap["fetch_failures"] == {}
    assert snap["fetch_calls"] == 0
    assert snap["web_fetch_used"] == 0


def test_m12_refund_fetch_restores_available_quota_not_requests():
    b = ResearchBudget(web_fetch_limit=3, valid_target_ids=("d1",))
    b.consume_fetch("d1")
    assert b.fetch_requests == 1
    assert b.fetch_calls == 1
    assert b.per_claim["d1"]["fetch"] == 1
    b.refund_fetch("d1")
    assert b.fetch_requests == 1
    assert b.fetch_calls == 0
    assert b.per_claim["d1"]["fetch"] == 0
    # 下限 0
    b.refund_fetch("d1")
    assert b.fetch_calls == 0
    assert b.per_claim["d1"]["fetch"] == 0


# ── CONTENT_FIRST 无条件预留 ─────────────────────────────────────────
def test_m12_content_first_fetch_unconditional_reserve():
    """d2 在 need_fetch 时，c* fetch 被拒；d2 可 fetch。"""
    b = ResearchBudget(
        web_fetch_limit=3,
        web_search_limit=4,
        valid_target_ids=("d2", "c1"),
        priority_direction_ids=("d2",),
    )
    b.consume_search("d2")
    assert b.directions_needing_fetch_reserve() == ["d2"]
    with pytest.raises(BudgetExceeded) as ei:
        b.consume_fetch("c1")
    assert "CONTENT_FIRST_RESERVED" in str(ei.value)
    b.consume_fetch("d2")
    assert b.fetch_calls == 1
    assert "d2" not in b.directions_needing_fetch_reserve()
    # d2 已占用 fetch 后，c1 可 fetch
    b.consume_fetch("c1")


def test_m12_fail_limit_releases_reserve():
    """同 target 连续失败达上限后不再出现在 need_fetch。"""
    b = ResearchBudget(
        web_fetch_limit=5,
        valid_target_ids=("d2", "c1"),
        priority_direction_ids=("d2",),
    )
    b.consume_search("d2")
    assert b.directions_needing_fetch_reserve() == ["d2"]

    for _ in range(FETCH_FAIL_LIMIT):
        b.consume_fetch("d2")
        b.refund_fetch("d2")
        b.record_fetch_failure("d2")

    assert b.fetch_failures["d2"] >= FETCH_FAIL_LIMIT
    assert b.directions_needing_fetch_reserve() == []
    # 失去预留保护后，c1 可 fetch
    b.consume_fetch("c1")


# ── web_fetch 工具路径 ────────────────────────────────────────────────
def test_m12_web_fetch_exception_refunds_and_counts_request(monkeypatch):
    """403/异常：fetch_requests+1，fetch_successes 不变，fetch_calls 退还。"""

    def boom(url: str, claim_id: str = ""):
        raise RuntimeError("HTTP 403 Forbidden")

    monkeypatch.setattr(
        "app.services.external_web_client.web_fetch", boom
    )
    b = ResearchBudget(web_fetch_limit=3, valid_target_ids=("d1",))
    c = EvidenceCollector()
    fetch = _tool_by_name(_build_tools(b, c), "web_fetch")
    out = fetch.invoke({"url": "https://example.com/x", "target_id": "d1"})
    assert "403" in out or "failed" in out.lower()
    assert b.fetch_requests == 1
    assert b.fetch_successes == 0
    assert b.fetch_calls == 0
    assert b.per_claim["d1"]["fetch"] == 0
    assert b.fetch_failures["d1"] == 1
    snap = b.snapshot()
    assert snap["fetch_requests"] == 1
    assert snap["fetch_successes"] == 0
    assert snap["web_fetch_used"] == 0


def test_m12_web_fetch_unreadable_treated_as_failure(monkeypatch):
    def empty_ok(url: str, claim_id: str = ""):
        return {
            "ok": True,
            "final_url": url,
            "cards": [
                {
                    "kind": "page_excerpt",
                    "title": "t",
                    "url": url,
                    "snippet": "短",  # 不可读
                    "target_id": claim_id,
                }
            ],
        }

    monkeypatch.setattr(
        "app.services.external_web_client.web_fetch", empty_ok
    )
    b = ResearchBudget(web_fetch_limit=3, valid_target_ids=("d1",))
    c = EvidenceCollector()
    fetch = _tool_by_name(_build_tools(b, c), "web_fetch")
    out = fetch.invoke({"url": "https://example.com/x", "target_id": "d1"})
    data = json.loads(out)
    assert data["ok"] is False
    assert b.fetch_requests == 1
    assert b.fetch_successes == 0
    assert b.fetch_calls == 0
    assert b.fetch_failures["d1"] == 1
    assert c.cards == []


def test_m12_web_fetch_readable_success(monkeypatch):
    body = _readable_body()

    def ok_page(url: str, claim_id: str = ""):
        return {
            "ok": True,
            "final_url": url,
            "cards": [
                {
                    "kind": "page_excerpt",
                    "title": "ok",
                    "url": url,
                    "snippet": body,
                    "target_id": claim_id,
                }
            ],
        }

    monkeypatch.setattr(
        "app.services.external_web_client.web_fetch", ok_page
    )
    b = ResearchBudget(web_fetch_limit=3, valid_target_ids=("d1",))
    c = EvidenceCollector()
    fetch = _tool_by_name(_build_tools(b, c), "web_fetch")
    out = fetch.invoke({"url": "https://example.com/ok", "target_id": "d1"})
    data = json.loads(out)
    assert data["ok"] is True
    assert b.fetch_requests == 1
    assert b.fetch_successes == 1
    assert b.fetch_calls == 1
    assert b.fetch_failures.get("d1", 0) == 0
    assert len(c.cards) == 1


def test_m12_fail_limit_releases_reserve_via_tool(monkeypatch):
    def boom(url: str, claim_id: str = ""):
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(
        "app.services.external_web_client.web_fetch", boom
    )
    b = ResearchBudget(
        web_fetch_limit=5,
        valid_target_ids=("d2", "c1"),
        priority_direction_ids=("d2",),
    )
    b.consume_search("d2")
    c = EvidenceCollector()
    fetch = _tool_by_name(_build_tools(b, c), "web_fetch")
    for _ in range(FETCH_FAIL_LIMIT):
        fetch.invoke({"url": "https://example.com/blocked", "target_id": "d2"})
    assert b.fetch_failures["d2"] >= FETCH_FAIL_LIMIT
    assert b.directions_needing_fetch_reserve() == []
    assert any(
        e.get("kind") == "fetch_reserve_released" for e in c.events
    )
    # 预留释放后 c1 可抓
    b.consume_fetch("c1")


def test_m12_fetch_requests_hard_cap_despite_refunds(monkeypatch):
    """发起前 fetch_requests >= web_fetch_limit 则拒绝（即使 fetch_calls 因退还变小）。"""

    def boom(url: str, claim_id: str = ""):
        raise RuntimeError("fail")

    monkeypatch.setattr(
        "app.services.external_web_client.web_fetch", boom
    )
    b = ResearchBudget(web_fetch_limit=2, valid_target_ids=("d1",))
    c = EvidenceCollector()
    fetch = _tool_by_name(_build_tools(b, c), "web_fetch")
    fetch.invoke({"url": "https://example.com/1", "target_id": "d1"})
    fetch.invoke({"url": "https://example.com/2", "target_id": "d1"})
    assert b.fetch_requests == 2
    assert b.fetch_calls == 0
    out = fetch.invoke({"url": "https://example.com/3", "target_id": "d1"})
    assert "HARD_STOP" in out
    assert "request budget" in out
    assert b.fetch_requests == 2
