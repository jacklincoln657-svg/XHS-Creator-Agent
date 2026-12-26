# -*- coding: utf-8 -*-
"""摸底阅读卡 / 评论快照补跑（无 LLM）。"""
from __future__ import annotations

from app.models.schemas import CommentAnalysisSnapshot, NoteBundle, NoteMetaMetrics
from app.services.note_bundle_store import load_bundle, save_bundle
from app.services.research.sample_cards import (
    build_creation_hint,
    build_reading_card_dict,
    enrich_comment_snapshots_for_items,
    format_sample_card,
    mentioned_sample_indices,
    normalize_kept_sample_note_ids,
)
from app.services.research.session_store import heal_patch_for_session


def test_mentioned_sample_indices():
    assert mentioned_sample_indices("看看第2条和第3篇") == [2, 3]
    assert mentioned_sample_indices("整体什么类型") == []


def test_creation_hint_missing_comments_not_low_value():
    hint = build_creation_hint(bundle=None, has_comment_raw=False)
    assert "正文" in hint
    assert "偏弱" not in hint


def test_reading_card_dict_keeps_comment_count_when_no_raw():
    bundle = NoteBundle(
        note_id="aaaabbbbccccddddeeeeffff",
        title="高评帖",
        raw_content="正文角度示例" * 20,
        comments_raw=[],
        comment_snapshot=None,
        meta_metrics=NoteMetaMetrics(likes=1, collects=2, comments=698),
    )
    card = build_reading_card_dict(
        index=1,
        note_id=bundle.note_id,
        item={"title": bundle.title, "likes": 1, "favorites": 2, "comments": 698},
        bundle=bundle,
    )
    assert card["comments"] == 698
    assert card["comments_missing_raw"] is True
    assert "698" in card["audience_line"]
    assert "未获取评论原文" in card["audience_line"]
    assert "偏弱" not in card["creation_hint"]
    assert len(card["body_excerpt"]) <= 220


def test_creation_hint_controversy_and_consensus():
    snap = CommentAnalysisSnapshot(
        discussion_topic="t",
        consensus="大家都觉得氛围淡了",
        controversy="是否算退步",
        audience_dislikes="无有效信息",
        core_viewpoints=["无有效信息"],
        sentiment_trend="讨论",
        golden_quotes=[],
    )
    bundle = NoteBundle(
        note_id="bbbbaaaaccccddddeeeeffff",
        title="争议帖",
        comments_raw=["说得对"],
        comment_snapshot=snap,
    )
    assert "观点对照" in build_creation_hint(bundle=bundle, has_comment_raw=True)
    snap2 = CommentAnalysisSnapshot(
        discussion_topic="t",
        consensus="氛围比数值重要",
        controversy="无有效信息",
        audience_dislikes="无有效信息",
        core_viewpoints=["无有效信息"],
        sentiment_trend="安利",
        golden_quotes=[],
    )
    bundle.comment_snapshot = snap2
    assert "认同" in build_creation_hint(bundle=bundle, has_comment_raw=True)


def test_format_sample_card_includes_comments_and_snapshot():
    snap = CommentAnalysisSnapshot(
        discussion_topic="叙事向独立游戏",
        consensus="氛围比数值重要",
        controversy="是否算硬核",
        audience_dislikes="清单体",
        core_viewpoints=["少打分"],
        sentiment_trend="安利讨论",
        golden_quotes=["这游戏像在散步"],
    )
    bundle = NoteBundle(
        note_id="aaaabbbbccccddddeeeeffff",
        title="Steam 新作氛围 RPG",
        raw_content="月下学院的日常",
        comments_raw=["太美了", "有点闷"],
        comment_snapshot=snap,
        meta_metrics=NoteMetaMetrics(likes=10, collects=2, comments=8),
    )
    card = format_sample_card(
        index=1,
        note_id=bundle.note_id,
        item={"title": bundle.title, "likes": 10, "favorites": 2, "comments": 8},
        bundle=bundle,
    )
    assert "[#1 | note_id: aaaabbbbccccddddeeeeffff]" in card
    assert "月下学院" in card
    assert "太美了" in card
    assert "氛围比数值重要" in card
    assert "这游戏像在散步" in card


def test_normalize_kept_sample_note_ids_ordinal_and_title():
    ordered = ["nid-a", "nid-b", "nid-c"]
    titles = {"nid-a": "Moonlight Pale", "nid-b": "胧の市", "nid-c": "其他"}
    got = normalize_kept_sample_note_ids(
        ["2", "#1", "第3篇", "胧"],
        ordered_note_ids=ordered,
        titles_by_id=titles,
    )
    assert got == ["nid-b", "nid-a", "nid-c"]


def test_heal_patch_clears_stale_preview_when_materials_exist():
    patch = heal_patch_for_session(
        {
            "stage": "brief_ready",
            "crawl_preview": {"preview_id": "x" * 32},
            "material_refs": {"note_ids": ["n1"], "run_id": "r1"},
        }
    )
    assert patch.get("stage") == "sample_ready"
    assert patch.get("clear_crawl_preview") is True
    assert heal_patch_for_session({"stage": "sample_ready", "material_refs": {}}) == {}


def test_enrich_only_analyzes_missing_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", tmp_path)
    has_snap = CommentAnalysisSnapshot(
        discussion_topic="已有",
        consensus="已有",
        controversy="无有效信息",
        audience_dislikes="无有效信息",
        core_viewpoints=["无有效信息"],
        sentiment_trend="讨论",
        golden_quotes=[],
    )
    b1 = NoteBundle(
        note_id="111111111111111111111111",
        title="已分析",
        comments_raw=["旧评"],
        comment_snapshot=has_snap,
        meta_metrics=NoteMetaMetrics(likes=99),
    )
    b2 = NoteBundle(
        note_id="222222222222222222222222",
        title="待分析",
        comments_raw=["新评：节奏很舒服"],
        comment_snapshot=None,
        meta_metrics=NoteMetaMetrics(likes=3),
    )
    save_bundle(b1)
    save_bundle(b2)

    called = []

    def fake_analyze(comments, *, note_title=""):
        called.append(note_title)
        return CommentAnalysisSnapshot(
            discussion_topic="新快照",
            consensus="节奏舒服",
            controversy="无有效信息",
            audience_dislikes="无有效信息",
            core_viewpoints=["无有效信息"],
            sentiment_trend="安利",
            golden_quotes=["节奏很舒服"],
        )

    stats = enrich_comment_snapshots_for_items(
        [
            {
                "note_id": b1.note_id,
                "url": "https://www.xiaohongshu.com/explore/" + b1.note_id,
                "likes": 99,
            },
            {
                "note_id": b2.note_id,
                "url": "https://www.xiaohongshu.com/explore/" + b2.note_id,
                "likes": 3,
            },
        ],
        max_analyze=4,
        analyze_fn=fake_analyze,
    )
    assert called == ["待分析"]
    assert stats["analyzed"] == 1
    updated = load_bundle(b2.note_id)
    assert updated and updated.comment_snapshot
    assert updated.comment_snapshot.consensus == "节奏舒服"
    still = load_bundle(b1.note_id)
    assert still and still.comment_snapshot.discussion_topic == "已有"


# ── 阶段六 A6-11：分析上限与评论采集预算统一 ──────────────────────────


def test_comment_analyze_max_aligned_with_comment_budget():
    """评论分析上限必须 ≥ 评论采集预算，否则采到的评论进不了快照。

    此前 max_analyze=4 而 max_comment_reads=6/20 —— 采集了却分析不过来，
    Writer 只能看到原话、看不到「讨论主题/共识/分歧/雷点/金句」。
    """
    from app.services.research.budget import budget_from_tier
    from app.services.research.sample_cards import COMMENT_ANALYZE_MAX

    for tier in ("standard", "deep"):
        b = budget_from_tier(tier)
        assert COMMENT_ANALYZE_MAX >= b.max_comment_reads, (
            f"{tier} 档分析上限 {COMMENT_ANALYZE_MAX} < 评论采集预算 "
            f"{b.max_comment_reads}；采集到的评论会有部分进不了快照"
        )


def test_comment_analyze_max_covers_selection_cap():
    """分析上限应覆盖入选硬上限（每篇入选素材都能有评论洞察）。"""
    from app.services.research.hybrid_material_selector import MAX_SELECTION_CAP
    from app.services.research.sample_cards import COMMENT_ANALYZE_MAX

    assert COMMENT_ANALYZE_MAX >= MAX_SELECTION_CAP


def test_enrich_default_max_is_unified_constant():
    """默认上限必须是统一常量（不能各调用点各写一个数字）。"""
    import inspect

    from app.services.research.sample_cards import (
        COMMENT_ANALYZE_MAX,
        enrich_comment_snapshots_for_items,
    )

    sig = inspect.signature(enrich_comment_snapshots_for_items)
    assert sig.parameters["max_analyze"].default == COMMENT_ANALYZE_MAX


def test_material_chat_no_hardcoded_max_analyze():
    """material_chat_service 不得再硬编码 max_analyze=4。"""
    from pathlib import Path

    src = (
        Path("app/services/research/material_chat_service.py").read_text(
            encoding="utf-8"
        )
    )
    assert "max_analyze=4" not in src, "material_chat 仍硬编码 max_analyze=4"


def test_sync_route_no_hardcoded_max_analyze():
    """sync_run_materials 不得再硬编码 max_analyze=4。"""
    from pathlib import Path

    src = Path("app/api/routes_research_session.py").read_text(encoding="utf-8")
    assert "max_analyze=4" not in src, "sync 路由仍硬编码 max_analyze=4"
