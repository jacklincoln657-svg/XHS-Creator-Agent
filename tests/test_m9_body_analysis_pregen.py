"""M9：全文分析前移、缓存共用、evidence 结构化预算。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, List
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import (
    BodyClaim,
    BodyEvidence,
    NoteBodyAnalysis,
    NoteItem,
)
from app.services import content_opportunity as co
from app.services.body_analysis_resolve import resolve_body_analysis
from app.services.direct.insights_service import items_to_note_items
from app.services.writing_ammo import _resolve_body_analysis


def test_m9_shared_resolver_is_same_object():
    assert _resolve_body_analysis is resolve_body_analysis


def test_m9_max_notes_and_budget_constants():
    assert co.MAX_NOTES == 20
    assert co.MAX_EVIDENCE_CHARS == 4500
    assert co.EVIDENCE_INPUT_BUDGET >= 14000
    # items_to_note_items 默认 20
    items = [{"title": f"t{i}", "content": "c", "url": f"https://x/{i}"} for i in range(25)]
    notes = items_to_note_items(items)
    assert len(notes) == 20


def test_m9_fit_budget_keeps_valid_json_and_records_omission():
    notes = []
    for i in range(20):
        claims = [
            {
                "claim_type": "content",
                "text": f"claim text {i}-{j} " + ("详" * 40),
                "excerpt": "摘录" * 40,
                "verification": "third_party_unverified",
                "is_core_claim": j == 0,
            }
            for j in range(8)
        ]
        notes.append(
            {
                "note_id": f"n{i}",
                "title": f"标题{i}" + ("长" * 20),
                "body_excerpt": "正文" * 200,
                "claims": claims,
                "metrics": {"likes": 1, "favorites": 1, "comments": 1},
                "snapshot": {
                    "discussion_topic": "话题" * 20,
                    "consensus": "共识" * 20,
                    "controversy": "争议" * 20,
                    "audience_dislikes": "嫌" * 20,
                    "core_viewpoints": ["观点"] * 4,
                    "golden_quotes": ["金句"] * 3,
                },
                "comment_samples": [f"评论{k}" + ("长" * 30) for k in range(8)],
            }
        )
    evidence = {
        "notes": notes,
        "observed_facts": [],
        "limitations": [],
        "note_ids_used": [f"n{i}" for i in range(20)],
    }
    raw_len = len(json.dumps(evidence, ensure_ascii=False))
    assert raw_len > co.EVIDENCE_INPUT_BUDGET

    fitted = co._fit_evidence_budget(evidence, budget=co.EVIDENCE_INPUT_BUDGET)
    ev_json = json.dumps(fitted, ensure_ascii=False)
    assert len(ev_json) <= co.EVIDENCE_INPUT_BUDGET
    # 必须可反序列化（不得硬截断制造非法 JSON）
    parsed = json.loads(ev_json)
    assert isinstance(parsed.get("notes"), list)
    if fitted.get("_omitted") and fitted["_omitted"].get("dropped_notes"):
        assert any("省略整篇" in x or "预算" in x for x in (fitted.get("limitations") or []))


def test_m9_fit_budget_clears_body_when_claims_present():
    evidence = {
        "notes": [
            {
                "note_id": "n1",
                "title": "t",
                "body_excerpt": "x" * 5000,
                "claims": [
                    {
                        "claim_type": "content",
                        "text": "有用事实",
                        "excerpt": "原文摘录",
                        "verification": "third_party_unverified",
                        "is_core_claim": True,
                    }
                ],
                "metrics": {},
                "snapshot": {},
                "comment_samples": [],
            }
        ],
        "observed_facts": [],
        "limitations": [],
        "note_ids_used": ["n1"],
    }
    # 人为压低预算，迫使走到 body 让位
    fitted = co._fit_evidence_budget(evidence, budget=400)
    assert fitted["notes"][0]["body_excerpt"] == ""
    assert fitted["notes"][0]["claims"][0]["text"] == "有用事实"


def test_m9_gather_uses_shared_resolver_and_caches(monkeypatch):
    calls: List[str] = []

    def fake_analyze(bundle: Any) -> NoteBodyAnalysis:
        calls.append(str(getattr(bundle, "note_id", "")))
        return NoteBodyAnalysis(
            note_id=str(getattr(bundle, "note_id", "") or "n1"),
            title="t",
            body_chars=100,
            body_total_chars=100,
            claims=[
                BodyClaim(
                    claim_type="content",
                    text="等车时哼歌识曲",
                    evidence=[
                        BodyEvidence(excerpt="等车时哼歌识曲的现场", verified=True)
                    ],
                    is_core_claim=True,
                )
            ],
            analysis_version="test",
            content_fingerprint="fp",
        )

    bundle = MagicMock()
    bundle.note_id = "note_m9_1"
    bundle.title = "鹿乃现场"
    bundle.raw_content = "前言" * 50 + "等车时哼歌识曲的现场" + "后记" * 50
    bundle.comment_snapshot = None
    bundle.comments_raw = []
    bundle.meta_metrics = None
    bundle.body_analysis = None

    monkeypatch.setattr(co, "load_bundle", lambda nid: bundle)
    monkeypatch.setattr(
        "app.services.body_analysis_resolve.load_body_analysis", lambda nid: None
    )
    written: List[Any] = []
    monkeypatch.setattr(
        "app.services.body_analysis_resolve.write_body_analysis",
        lambda nid, a: written.append((nid, a)),
    )
    # is_reusable：第一次无缓存；第二次若传同一 analysis 应命中
    from app.services import body_evidence as be

    monkeypatch.setattr(be, "compute_body_analysis_version", lambda: "test")
    monkeypatch.setattr(
        be,
        "is_reusable",
        lambda cached, raw_content="", analysis_version="": cached is not None
        and getattr(cached, "has_valid_result", False),
    )

    note = NoteItem(
        title="鹿乃现场",
        content=bundle.raw_content,
        url="https://www.xiaohongshu.com/explore/note_m9_1",
        likes=1,
        favorites=1,
        comments=0,
    )
    monkeypatch.setattr(co, "_resolve_note_id", lambda n: "note_m9_1")

    ev1 = co.gather_note_evidence(
        [note], body_analyze_fn=fake_analyze, persist=True, max_notes=1
    )
    assert calls == ["note_m9_1"]
    assert written
    assert ev1["notes"][0]["claims"]
    assert any("等车时哼歌识曲" in c["text"] for c in ev1["notes"][0]["claims"])
    assert ev1["analysis_tasks"] == 1

    # 缓存命中：第二次不再调 analyze
    bundle.body_analysis = written[0][1]
    ev2 = co.gather_note_evidence(
        [note], body_analyze_fn=fake_analyze, persist=True, max_notes=1
    )
    assert calls == ["note_m9_1"]  # 仍为 1
    assert ev2["notes"][0]["claims"]


def test_m9_analysis_fail_degrades_without_fake_full_read(monkeypatch):
    def boom(bundle: Any) -> NoteBodyAnalysis:
        raise RuntimeError("llm down")

    bundle = MagicMock()
    bundle.note_id = "n_fail"
    bundle.title = "失败篇"
    bundle.raw_content = "正文内容足够长" * 20
    bundle.comment_snapshot = None
    bundle.comments_raw = []
    bundle.meta_metrics = None
    bundle.body_analysis = None

    monkeypatch.setattr(co, "load_bundle", lambda nid: bundle)
    monkeypatch.setattr(
        "app.services.body_analysis_resolve.load_body_analysis", lambda nid: None
    )
    monkeypatch.setattr(co, "_resolve_note_id", lambda n: "n_fail")
    from app.services import body_evidence as be

    monkeypatch.setattr(be, "compute_body_analysis_version", lambda: "v")
    monkeypatch.setattr(be, "is_reusable", lambda *a, **k: False)

    note = NoteItem(title="失败篇", content=bundle.raw_content, url="https://x/n_fail")
    ev = co.gather_note_evidence([note], body_analyze_fn=boom, persist=True, max_notes=1)
    assert ev["notes"][0]["claims"] == []
    assert any("正文分析失败" in x for x in ev["limitations"])
