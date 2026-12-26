# -*- coding: utf-8 -*-
"""O1/O2：PreRank 入选明细 + DeepRank 决策明细持久化（观测不改筛选）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import NoteItem, SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.deeprank import (
    collect_matched_terms,
    deeprank_score,
    deeprank_select,
)
from app.services.research.models import CandidateCard, ResearchStatus
from app.services.research.prerank import (
    prerank_candidates,
    serialize_prerank_selected,
    serialize_recall_pool,
)


def _note(**kwargs) -> NoteItem:
    defaults = dict(
        title="t",
        content="正文内容足够长" * 20,
        likes=10,
        favorites=2,
        comments=1,
        url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaaaaaaaaaa",
    )
    defaults.update(kwargs)
    return NoteItem(**defaults)


def test_o1_serialize_matches_actual_prerank_selected_not_full_pool():
    cards = []
    for i in range(6):
        cards.append(
            CandidateCard(
                url=f"https://x/{i}",
                keyword="q1" if i < 3 else "q2",
                keywords=["q1"] if i < 3 else ["q2"],
                title=f"龙珠 入门 {i}" if i % 2 == 0 else f"其他 {i}",
                list_likes=100 - i,
                author=f"A{i}",
            )
        )
    selected, meta = prerank_candidates(
        cards,
        top_k=3,
        topic_words=["龙珠"],
        executed_queries=["q1", "q2"],
        return_meta=True,
    )
    rows = serialize_prerank_selected(selected)
    assert len(selected) >= 1
    assert len(rows) == len(selected)
    assert len(selected) <= 3
    assert {r["url"] for r in rows} == {c.url for c in selected}
    # 不得把全池 6 条误标为 top_k
    assert len(rows) < len(cards)
    for card, row in zip(selected, rows):
        assert row["url"] == card.url
        assert row["score"] == float(card.prerank_score)
        assert row["reason"] == card.prerank_reason
        assert row["keyword"] == card.keyword
        # 分数来自执行副作用，非默认 0（有赞/标题时）
        assert card.prerank_score != 0.0 or "无列表互动字段" in (card.prerank_reason or "")


def test_o1_budget_used_prerank_selected_from_crawler_path():
    req = SearchCrawlRequest(
        keywords=["q"],
        target_count=2,
        budget_tier="fast",
        skip_intent_gate=True,
        topic_words=["龙珠"],
    )
    crawler = XHSCrawler(req, run_id="o1_test")
    for i in range(5):
        crawler.pool.add(
            CandidateCard(
                url=f"https://www.xiaohongshu.com/explore/{'b'*24}{i}",
                keyword="q",
                keywords=["q"],
                title=f"龙珠笔记{i}",
                list_likes=50 - i,
                author=f"u{i}",
            )
        )
    ranked = crawler._prerank_with_coverage(top_k := 3)
    assert len(ranked) == 3
    assert len(crawler._prerank_selected_obs) == 3
    # 阶段 A：主链改为平台序截取，不再写入点赞评分
    assert crawler._prerank_phase_stats.get("mode") == "platform_order"
    status = ResearchStatus(code="ok", message="t", evidence_level="preliminary")
    status.preranked = 3
    resp = crawler._build_response(status)
    rows = (resp.budget_used or {}).get("prerank_selected") or []
    assert [r["url"] for r in rows] == [c.url for c in ranked]
    for card, row in zip(ranked, rows):
        assert row["reason"] == "platform_order"
        assert row["keyword"] == card.keyword
        assert row.get("score") is None


def test_funnel_recall_pool_and_prerank_decisions_in_budget_used():
    """漏斗：召回全池 + PreRank 入选/未入选均落盘；不改变入选集。"""
    req = SearchCrawlRequest(
        keywords=["q1", "q2"],
        target_count=2,
        budget_tier="fast",
        skip_intent_gate=True,
        topic_words=["龙珠"],
    )
    crawler = XHSCrawler(req, run_id="funnel_test")
    for i in range(6):
        crawler.pool.add(
            CandidateCard(
                url=f"https://www.xiaohongshu.com/explore/{'c'*23}{i}",
                keyword="q1" if i < 3 else "q2",
                keywords=["q1"] if i < 3 else ["q2"],
                title=f"龙珠 空贝关系 {i}" if i < 4 else f"其他 {i}",
                list_likes=200 - i * 10,
                author=f"a{i}",
                is_video=(i == 5),
            )
        )
    ranked = crawler._prerank_with_coverage(3)
    status = ResearchStatus(code="ok", message="t", evidence_level="preliminary")
    status.preranked = len(ranked)
    resp = crawler._build_response(status)
    bu = resp.budget_used or {}
    pool = bu.get("recall_pool") or []
    decisions = bu.get("prerank_decisions") or []
    assert len(pool) == 6
    assert all("title" in r and "list_likes" in r and "keyword" in r for r in pool)
    assert len(decisions) == 6
    selected_urls = {c.url for c in ranked}
    from_dec = {r["url"] for r in decisions if r.get("selected")}
    assert from_dec == selected_urls
    not_sel = [r for r in decisions if not r.get("selected")]
    assert len(not_sel) == 6 - len(ranked)
    video_rows = [r for r in decisions if r.get("skip_reason") == "视频剔除"]
    assert len(video_rows) == 1
    # 入选集与 O1 一致
    assert {r["url"] for r in (bu.get("prerank_selected") or [])} == selected_urls


def test_serialize_recall_pool_preserves_list_fields():
    cards = [
        CandidateCard(
            url="https://x/1",
            keyword="龙珠 悟空 贝吉塔 关系变化 分析",
            title="空贝关系变化",
            list_likes=88,
            author="u",
        )
    ]
    rows = serialize_recall_pool(cards)
    assert rows[0]["title"] == "空贝关系变化"
    assert rows[0]["list_likes"] == 88
    assert "悟空" in rows[0]["keyword"]


def test_o2_rejects_full_not_truncated_and_accept_matches_from_decision():
    anchors = ["龙珠"]
    rel = ["入门", "观看顺序"]
    keep = _note(
        title="龙珠入门顺序",
        content="龙珠 观看顺序 推荐" + ("详" * 40),
        url="https://www.xiaohongshu.com/explore/cccccccccccccccccccccccc",
        likes=5,
    )
    rej_ad = _note(
        title="商单合作",
        content="品牌合作投放广告请私信",
        url="https://www.xiaohongshu.com/explore/dddddddddddddddddddddddd",
    )
    rej_anchor = _note(
        title="无关短帖",
        content="今天天气不错",
        url="https://www.xiaohongshu.com/explore/eeeeeeeeeeeeeeeeeeeeeeee",
    )
    # 再加多条拒绝，验证完整 rejects（>12）
    more_rej = [
        _note(
            title=f"广告{i}",
            content="品牌合作投放广告",
            url=f"https://www.xiaohongshu.com/explore/{'f' * 24}{i}",
        )
        for i in range(14)
    ]
    pool = [keep, rej_ad, rej_anchor, *more_rej]

    plain_acc, plain_rej = deeprank_select(
        pool,
        topic_words=[],
        target_count=5,
        anchor_terms=anchors,
        relevance_terms=rel,
        min_comments=0,
    )
    meta_acc, meta_rej, meta = deeprank_select(
        pool,
        topic_words=[],
        target_count=5,
        anchor_terms=anchors,
        relevance_terms=rel,
        min_comments=0,
        return_meta=True,
    )
    # 观测开关不改变决策
    assert [n.url for n in plain_acc] == [n.url for n in meta_acc]
    assert plain_rej == meta_rej
    assert len(meta["rejects"]) == len(plain_rej)
    assert len(meta["rejects"]) > 12  # 完整，不只 12
    for row, s in zip(meta["rejects"], plain_rej):
        assert row["reason"] in s
        assert row["url"]
        assert row["note_id"]  # explore id 可抽

    assert len(meta["accepted"]) == len(meta_acc) == 1
    row = meta["accepted"][0]
    assert row["url"] == keep.url
    assert row["note_id"] == "cccccccccccccccccccccccc"
    text = f"{keep.title} {keep.content}"
    assert row["matched_anchors"] == collect_matched_terms(text, anchors)
    assert row["matched_task_terms"] == collect_matched_terms(text, rel)
    assert "龙珠" in row["matched_anchors"]
    assert "观看顺序" in row["matched_task_terms"]
    # score 与排序用分一致（无 policy 时即 deeprank_score）
    assert row["score"] == deeprank_score(
        keep, anchor_terms=anchors, relevance_terms=rel, retrieval_policy=None
    )


def test_o2_crawler_budget_persists_full_rejects_and_accepts():
    req = SearchCrawlRequest(
        keywords=["q"],
        target_count=2,
        budget_tier="fast",
        skip_intent_gate=True,
        topic_words=[],
    )
    crawler = XHSCrawler(req, run_id="o2_test")
    # Brief 信号：空 brief → anchors/rel 空；直接注入 obs 模拟 deeprank 后写入
    notes = [
        _note(
            title="龙珠攻略",
            content="龙珠正文" + ("x" * 100),
            url="https://www.xiaohongshu.com/explore/111111111111111111111111",
        ),
        _note(
            title="商单合作",
            content="品牌合作投放广告",
            url="https://www.xiaohongshu.com/explore/222222222222222222222222",
        ),
    ]
    # 走真实 deeprank_select 路径再写入 crawler 状态
    accepted, rejects, meta = deeprank_select(
        notes,
        topic_words=[],
        target_count=2,
        anchor_terms=["龙珠"],
        relevance_terms=["攻略"],
        min_comments=0,
        return_meta=True,
    )
    crawler.collected = accepted
    crawler._deeprank_obs = meta
    status = ResearchStatus(
        code="ok",
        message="t",
        evidence_level="preliminary",
        deep_fetched=2,
        deep_accepted=len(accepted),
    )
    resp = crawler._build_response(status)
    bu = resp.budget_used or {}
    assert len(bu.get("deeprank_rejects") or []) == len(meta["rejects"]) == len(rejects)
    assert len(bu.get("deeprank_accepted") or []) == len(accepted)
    assert bu["deeprank_accepted"][0]["matched_anchors"] == ["龙珠"]


def test_o1_o2_absent_when_no_run_stages_compatible():
    """旧路径：未跑 PreRank/DeepRank 时 budget_used 不含观测键（兼容）。"""
    req = SearchCrawlRequest(keywords=["q"], target_count=1, skip_intent_gate=True)
    crawler = XHSCrawler(req, run_id="compat")
    status = ResearchStatus(code="ok", message="empty", evidence_level="none")
    resp = crawler._build_response(status)
    bu = resp.budget_used or {}
    assert "prerank_selected" not in bu
    assert "deeprank_rejects" not in bu
    assert "deeprank_accepted" not in bu


def test_o2_matched_fields_empty_when_no_terms_configured():
    note = _note(title="任意标题", content="任意正文" * 30, likes=1)
    # topic_words 硬匹配路径：无 anchors/rel 时 matched 应为空列表（非伪造）
    acc, rej, meta = deeprank_select(
        [note],
        topic_words=["任意"],
        target_count=1,
        anchor_terms=[],
        relevance_terms=[],
        min_comments=0,
        return_meta=True,
    )
    assert len(acc) == 1 and not rej
    assert meta["accepted"][0]["matched_anchors"] == []
    assert meta["accepted"][0]["matched_task_terms"] == []
