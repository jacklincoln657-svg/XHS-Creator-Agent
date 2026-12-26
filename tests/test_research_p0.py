"""P0 检索模块单测：不依赖 Playwright / 小红书线上。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import NoteItem
from app.services.research.budget import MAX_SEARCH_QUERIES, budget_from_tier
from app.services.research.deeprank import deeprank_select, evidence_level, reject_reason
from app.services.research.models import CandidateCard
from app.services.research.pool import CandidatePool
from app.services.research.prerank import prerank_candidates
from app.services.agent_service import run_agent_pipeline
from app.models.schemas import AgentRunRequest
import asyncio


def test_budget_tiers():
    fast = budget_from_tier("fast")
    std = budget_from_tier("standard")
    deep = budget_from_tier("deep")
    assert fast.max_deep_reads < std.max_deep_reads < deep.max_deep_reads
    assert fast.max_comment_reads >= 0
    assert std.max_comment_reads >= fast.max_comment_reads
    assert fast.max_search_queries == std.max_search_queries == deep.max_search_queries == MAX_SEARCH_QUERIES
    assert fast.can_search()
    fast.search_queries_used = fast.max_search_queries
    assert not fast.can_search()


def test_pool_dedup_and_diversity_prerank():
    pool = CandidatePool(cache_ttl_sec=60)
    cards = [
        CandidateCard(url="https://x/1", keyword="a", author="A", list_likes=100, title="护肤心得"),
        CandidateCard(url="https://x/1", keyword="a", author="A", list_likes=100),  # dup
        CandidateCard(url="https://x/2", keyword="a", author="A", list_likes=80, title="护肤避雷"),
        CandidateCard(url="https://x/3", keyword="a", author="B", list_likes=50, title="其他"),
        CandidateCard(url="https://x/4", keyword="a", author="C", is_video=True, list_likes=999),
    ]
    added = pool.extend(cards)
    assert added == 4  # one dup skipped
    ranked = prerank_candidates(pool.all_cards(), top_k=3, topic_words=["护肤"])
    assert all(not c.is_video for c in ranked)
    assert len(ranked) <= 3
    # 无 list_likes 时也不应崩溃
    bare = [CandidateCard(url="https://x/9", keyword="a", author="Z")]
    ranked2 = prerank_candidates(bare, top_k=1)
    assert len(ranked2) == 1
    assert "无列表互动字段" in ranked2[0].prerank_reason


def test_deeprank_filters_and_evidence():
    notes = [
        NoteItem(title="商单合作", content="广告投放合作", likes=1000, comments=10, favorites=10),
        NoteItem(title="真实分享", content="用了一个月护肤", likes=20, comments=3, favorites=2, url="u1"),
        NoteItem(title="只有标题", content="只有标题", likes=5, comments=0, favorites=0, url="u2"),
    ]
    accepted, rejects = deeprank_select(
        notes, topic_words=["护肤"], min_comments=0, target_count=10
    )
    assert all("广告" not in (n.title + n.content) for n in accepted)
    assert any("广告词" in r for r in rejects)
    assert evidence_level(0, 3) == "none"
    assert evidence_level(1, 10) == "preliminary"
    assert evidence_level(5, 8) == "sufficient"


def test_reject_reason_topic():
    note = NoteItem(title="游戏", content="LOL 赛事", likes=1)
    assert reject_reason(note, topic_words=["护肤"]) == "话题词不匹配"


def test_deeprank_brief_anchors_drop_offtopic_when_topic_words_empty():
    """复现 81ffd380：topic_words=[] 时仍须消费 Brief 锚点，拒王者/金铲铲跑题帖。"""
    from app.services.research.deeprank import expand_anchor_terms

    noise = NoteItem(
        title="个人看法向的射手梯度排行",
        content="很多人问我练什么射手英雄比较好。#王者荣耀 #发育路",
        likes=413,
        comments=249,
        favorites=65,
        url="u-noise",
    )
    weak_s15 = NoteItem(
        title="给你15块，组建一支能赢下S15的队伍",
        content="#S15 #英雄联盟 #S15英雄联盟全球总决赛",
        likes=100,
        comments=20,
        favorites=10,
        url="u-s15",
    )
    ontopic = NoteItem(
        title="萨宁这局的争议操作",
        content="S15 萨宁被锐评的几个点，我不同意全网一边倒。",
        likes=40,
        comments=15,
        favorites=8,
        url="u-sanin",
    )
    anchors = expand_anchor_terms(["萨宁", "S15 萨宁"])
    # 修复前行为：空 topic_words → 全收
    before, _ = deeprank_select(
        [noise, weak_s15, ontopic], topic_words=[], min_comments=0, target_count=10
    )
    assert len(before) == 3
    # 修复后：锚点门槛
    after, rejects = deeprank_select(
        [noise, weak_s15, ontopic],
        topic_words=[],
        min_comments=0,
        target_count=10,
        anchor_terms=anchors,
        relevance_terms=["萨宁", "S15", "争议", "锐评"],
        exclude_terms=["美图", "壁纸"],
    )
    urls = {n.url for n in after}
    assert "u-noise" not in urls
    assert "u-sanin" in urls
    assert "u-s15" in urls  # 正文含 S15 锚点片段
    assert any("缺少主题锚点" in r or "相关词不匹配" in r for r in rejects)


def test_deeprank_exclude_terms_hard_reject():
    note = NoteItem(title="同款壁纸", content="高清美图壁纸打包", likes=10, comments=1)
    assert reject_reason(note, exclude_terms=["壁纸", "美图"]) == "排除词:壁纸"


def test_anchor_miss_soft_pass_long_body_with_relevance():
    """锚点未命中但正文够长且命中 relevance_terms → 软通过（workplace 误拒修复）。"""
    from app.services.research.deeprank import ANCHOR_MISS_SOFT_PASS_MIN_CHARS

    body = (
        "几段实习下来信息差极大，没人带教，刚适应业务就要离职换下一段。"
        "实习生比正职更痛苦不是因为自己笨。"
    )
    # pad to clear min length without inventing new topic words
    while len(body) < ANCHOR_MISS_SOFT_PASS_MIN_CHARS:
        body += " 适应期继续踩坑，权限少、已读不回。"
    note = NoteItem(title="实习比正职更痛苦", content=body, likes=10, comments=2)
    anchors = ["职场新人", "试用期适应困难"]
    rel = ["适应", "离职", "应届生"]
    assert (
        reject_reason(
            note,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=rel,
        )
        is None
    )


def test_anchor_miss_still_rejects_short_or_no_relevance():
    """短段子 / 无 relevance → 仍缺主题锚点（负例：职场心态表情包）。"""
    short = NoteItem(
        title="多从自己身上找原因吧",
        content=(
            "1. 平时上班有没有好好骂别人？2. 觉得委屈内耗就想想是不是太把别人当人了？"
            "#职场好心态 #打工人日常 #搞笑日常"
        ),
        likes=100,
        comments=10,
    )
    anchors = ["职场新人", "试用期适应困难"]
    rel = ["适应", "离职", "试用期", "职场新人", "应届生"]
    assert (
        reject_reason(
            short,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=rel,
        )
        == "缺少主题锚点"
    )
    # 长文但无 relevance 命中 → 仍拒（避免纯灌水过门）
    long_off = NoteItem(
        title="灌水",
        content=("今天天气不错出去玩了。" * 40),
        likes=1,
    )
    assert (
        reject_reason(
            long_off,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=rel,
        )
        == "缺少主题锚点"
    )


def test_workplace_run_c_saved_notes_soft_pass_regression():
    """离线复放 Run C 已落盘 NoteBundle：段子仍拒，实习长文软通过。"""
    import json
    from pathlib import Path

    from app.services.research.deeprank import brief_relevance_signals

    root = Path(__file__).resolve().parents[1]
    req_path = (
        root
        / "data/debug/baseline/mvp_delivery_20261023"
        / "retrieval_validate_workplace_20261024_reverify2"
        / "server_request.json"
    )
    if not req_path.is_file():
        return  # 证据目录不在环境中则跳过
    req = json.loads(req_path.read_text(encoding="utf-8"))
    sig = brief_relevance_signals(req["research_brief"])
    kwargs = dict(
        topic_words=list(req.get("topic_words") or []),
        min_comments=req.get("min_comments") or 0,
        min_likes=req.get("min_likes") or 0,
        min_favorites=req.get("min_favorites") or 0,
        relevance_terms=sig["relevance_terms"],
        exclude_terms=sig["exclude_terms"],
        anchor_terms=sig["anchors"],
    )

    def bundle_note(nid: str) -> NoteItem:
        b = json.loads((root / "data/raw/notes" / f"{nid}.json").read_text(encoding="utf-8"))
        m = b.get("meta_metrics") or {}
        return NoteItem(
            title=b.get("title") or "",
            content=b.get("raw_content") or "",
            likes=m.get("likes") or 0,
            favorites=m.get("collects") or 0,
            comments=m.get("comments") or 0,
            url=b.get("url") or "",
            author=b.get("author") or "",
            keyword_used=b.get("keyword_used") or "",
        )

    meme = "6ace0200000000001203ca5b"
    intern = "6a575bc7000000001702d9cb"
    assert reject_reason(bundle_note(meme), **kwargs) == "缺少主题锚点"
    assert reject_reason(bundle_note(intern), **kwargs) is None


def test_anchor_miss_soft_pass_long_relevance_keeps_short_meme_out():
    """workplace 审计：锚点未命中时，相关长文软通过；短段子仍拒。"""
    from app.services.research.deeprank import (
        ANCHOR_MISS_SOFT_PASS_MIN_CHARS,
        expand_anchor_terms,
    )

    anchors = expand_anchor_terms(
        ["职场新人", "应届生入职适应", "职场新人离职", "试用期适应困难"]
    )
    rel = [
        "职场新人",
        "入职",
        "适应",
        "试用期",
        "离职",
        "辞职",
        "融入",
        "痛点",
        "第一份工作",
        "应届生",
    ]
    # 审计素材 A：段子，无锚点、无 relevance → 仍拒
    meme = NoteItem(
        title="多从自己身上找原因吧",
        content=(
            "1. 平时上班有没有好好骂别人？2. 遇到问题少问自己为什么，多问别人凭什么 "
            "3. 脏话说出来了，心理就干净了 4. 觉得委屈内耗的时候，想想自己是不是太把别人当人了？ "
            "#职场好心态 #打工人日常 #职场感悟 #搞笑日常 #抽象"
        ),
        likes=100,
        comments=10,
        favorites=10,
        url="u-meme",
    )
    # 审计素材 B 形态：无「职场新人」锚点，但正文长且含 适应/离职
    intern_body = (
        "几段实习做下来才明白实习生往往比正职更痛苦。"
        "信息差极大，带教默认你会，追问只会得到「一直就这么做」。"
        "权责不对等，很多事实习生推动不了。总是处在 landing 期，刚适应业务就要离职换下一段。"
        "这不是因为自己笨，而是角色结构本身更痛。"
    )
    # 凑够软通过长度下限
    while len(intern_body) < ANCHOR_MISS_SOFT_PASS_MIN_CHARS:
        intern_body += "再补充一段真实适应期体会与离职念头的讨论。"
    intern = NoteItem(
        title="突然惊觉实习生比正职痛苦才是正常的",
        content=intern_body,
        likes=100,
        comments=10,
        favorites=10,
        url="u-intern",
    )
    # 短文仅有 relevance、无锚点 → 仍拒（防抬高 accepted 灌水）
    short_rel = NoteItem(
        title="适应好难",
        content="试用期想离职。",
        likes=10,
        comments=1,
        favorites=1,
        url="u-short",
    )
    # 仍可靠锚点通过的短帖
    anchor_hit = NoteItem(
        title="职场新人一直出错怎么办",
        content="我真的不是纸张吗#应届生",
        likes=10,
        comments=1,
        favorites=1,
        url="u-anchor",
    )

    assert (
        reject_reason(
            meme,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=rel,
        )
        == "缺少主题锚点"
    )
    assert (
        reject_reason(
            intern,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=rel,
        )
        is None
    )
    assert (
        reject_reason(
            short_rel,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=rel,
        )
        == "缺少主题锚点"
    )
    assert (
        reject_reason(
            anchor_hit,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=rel,
        )
        is None
    )

    accepted, rejects = deeprank_select(
        [meme, intern, short_rel, anchor_hit],
        topic_words=[],
        anchor_terms=anchors,
        relevance_terms=rel,
        target_count=10,
    )
    urls = {n.url for n in accepted}
    assert urls == {"u-intern", "u-anchor"}
    assert any("缺少主题锚点" in r and "多从自己" in r for r in rejects)


def test_anchor_soft_pass_does_not_rescue_esports_noise_without_relevance():
    """回归：王者跑题长文若无命中 Brief relevance，仍不能靠长度混过。"""
    from app.services.research.deeprank import expand_anchor_terms

    anchors = expand_anchor_terms(["萨宁", "S15 萨宁"])
    long_noise = NoteItem(
        title="个人看法向的射手梯度排行",
        content=(
            "很多人问我练什么射手英雄比较好。下面从发育路节奏、团战切入、"
            "装备选择一路讲开。" + ("王者荣耀打野节奏分析。" * 40)
        ),
        likes=400,
        comments=200,
        favorites=50,
        url="u-long-noise",
    )
    assert len(long_noise.content or "") >= 280
    assert (
        reject_reason(
            long_noise,
            topic_words=[],
            anchor_terms=anchors,
            relevance_terms=["萨宁", "S15", "争议", "锐评"],
        )
        == "缺少主题锚点"
    )


def test_agent_hard_fail_on_empty_items():
    async def _run():
        await run_agent_pipeline(AgentRunRequest(items=[]))

    try:
        asyncio.run(_run())
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "没有可用笔记" in str(e)


if __name__ == "__main__":
    test_budget_tiers()
    test_pool_dedup_and_diversity_prerank()
    test_deeprank_filters_and_evidence()
    test_reject_reason_topic()
    test_agent_hard_fail_on_empty_items()
    print("ALL P0 RESEARCH TESTS PASSED")
