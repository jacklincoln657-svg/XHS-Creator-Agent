"""M11：片段级 evidence_value 裁剪（纯 Python，不调 LLM）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.content_opportunity import (
    ContentOpportunity,
    EvidenceRef,
    OpportunityPack,
    _apply_evidence_value_filter,
    _build_evidence_catalog,
    _finalize_opportunities,
    _parse_evidence_value_map,
)


def test_catalog_assigns_stable_ids():
    evidence = {
        "notes": [
            {
                "note_id": "n1",
                "title": "repo",
                "body_excerpt": "",
                "claims": [
                    {"text": "歌曲清单很全", "excerpt": "歌单"},
                    {"text": "厕所在三楼", "excerpt": "厕所"},
                ],
                "comment_samples": ["好听哭了"],
                "snapshot": {"golden_quotes": ["副歌太抓耳"]},
            }
        ]
    }
    by_id = _build_evidence_catalog(evidence)
    assert "E1" in by_id and "E2" in by_id
    assert evidence["evidence_catalog"][0]["evidence_id"] == "E1"
    texts = {v["text"] for v in by_id.values()}
    assert any("厕所" in t for t in texts)
    assert any("歌曲" in t or "歌单" in t for t in texts)


def test_none_fragment_removed_supporting_kept():
    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="入门听歌路径",
            audience_need="想知道从哪听",
            claim_type="interpretation",
            evidence=[
                EvidenceRef("n1", "repo", "body", "厕所在三楼", evidence_id="E2"),
                EvidenceRef("n1", "repo", "body", "歌曲清单很全", evidence_id="E1"),
            ],
        )
    ]
    value_by_id = {"E1": "direct", "E2": "none"}
    out = _apply_evidence_value_filter(opps, pack=pack, value_by_id=value_by_id)
    assert len(out) == 1
    assert len(out[0].evidence) == 1
    assert out[0].evidence[0].evidence_id == "E1"
    assert "厕所" not in out[0].evidence[0].text


def test_all_none_drops_opportunity():
    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="标签帖",
            audience_need="无",
            evidence=[
                EvidenceRef("n2", "tag", "body", "#鹿乃#设计", evidence_id="E9"),
            ],
        )
    ]
    out = _apply_evidence_value_filter(
        opps, pack=pack, value_by_id={"E9": "none"}
    )
    assert out == []
    assert any("m11_dropped_empty" in d for d in pack.degraded)


def test_all_supporting_keeps_note_but_not_observed_fact():
    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="现场共鸣",
            audience_need="想感受气氛",
            claim_type="observed_fact",
            evidence=[
                EvidenceRef("n1", "repo", "comment", "听哭了", evidence_id="E3"),
                EvidenceRef("n1", "repo", "body", "副歌抓耳", evidence_id="E4"),
            ],
        )
    ]
    out = _apply_evidence_value_filter(
        opps,
        pack=pack,
        value_by_id={"E3": "supporting", "E4": "supporting"},
    )
    assert len(out) == 1
    assert len(out[0].evidence) == 2
    assert out[0].claim_type == "interpretation"


def test_unrated_defaults_to_direct():
    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="t",
            audience_need="a",
            evidence=[EvidenceRef("n", "t", "body", "有用信息", evidence_id="E5")],
        )
    ]
    out = _apply_evidence_value_filter(
        opps, pack=pack, value_by_id={}, unrated=1
    )
    assert len(out) == 1
    assert out[0].evidence[0].text == "有用信息"
    assert any("未获得价值判断" in x for x in pack.limitations)


def test_finalize_integrates_m11_before_strength():
    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="推荐路径",
            audience_need="入门",
            claim_type="interpretation",
            evidence=[
                EvidenceRef("n1", "a", "body", "票价很贵", evidence_id="E1"),
                EvidenceRef("n1", "a", "body", "成名作是X", evidence_id="E2"),
            ],
        )
    ]
    kept = _finalize_opportunities(
        opps,
        pack=pack,
        focus_terms=["推荐"],
        evidence_value_by_id={"E1": "none", "E2": "direct"},
    )
    assert len(kept) == 1
    assert len(kept[0].evidence) == 1
    assert kept[0].evidence[0].evidence_id == "E2"


def test_parse_evidence_value_ignores_unknown_ids():
    parsed = {
        "evidence_value": [
            {"evidence_id": "E1", "value": "direct"},
            {"evidence_id": "E99", "value": "none"},
            {"evidence_id": "E2", "value": "bogus"},
        ]
    }
    m, unrated = _parse_evidence_value_map(parsed, known_ids=["E1", "E2"])
    assert m == {"E1": "direct"}
    assert unrated == 1
