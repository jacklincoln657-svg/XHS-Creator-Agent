"""REPLAY：用已落盘参考卡 v1 + 历史检索结果做有卡/无卡对照。非 REAL_CRAWL。"""

from __future__ import annotations

import json
from pathlib import Path

from app.models.schemas import CreatorReferenceProfile, NoteItem, ResearchBrief
from app.services.research.deeprank import deeprank_select
from app.services.research.models import CandidateCard
from app.services.research.prerank import prerank_candidates
from app.services.retrieval_policy import (
    brief_compatible_with_policy,
    merge_search_keywords,
    policy_from_profile,
)

PROFILE_V1 = Path(
    "data/raw/creator_reference_profiles/36b312779e134a40908cc944f7e7a9e4/versions/1.json"
)
RUN_RESULT = Path("data/raw/research_runs/dc6c40344c8c42db8a619384ea11ab4f/result.json")


def _load_policy():
    rec = CreatorReferenceProfile.model_validate(
        json.loads(PROFILE_V1.read_text(encoding="utf-8"))
    )
    return rec, policy_from_profile(rec)


def _items_from_run() -> list[NoteItem]:
    raw = json.loads(RUN_RESULT.read_text(encoding="utf-8"))
    notes = []
    for it in raw.get("items") or []:
        notes.append(
            NoteItem(
                title=it.get("title") or "",
                content=(it.get("content") or "")[:800],
                likes=int(it.get("likes") or 0),
                comments=int(it.get("comments") or 0),
                favorites=int(it.get("favorites") or 0),
                url=it.get("url"),
                author=it.get("author"),
            )
        )
    return notes


def test_replay_matched_weekly_release_intent():
    rec, policy = _load_policy()
    assert rec.collection.comments_ok == 0
    brief = ResearchBrief.model_validate(
        dict(
            status="ready",
            subject="泛Vocaloid 本周新发行汇总",
            task_goal="找周更发行清单向材料",
            search_keywords=["Vocaloid 推荐", "虚拟歌手 入坑"],
            aliases=["虚拟歌手"],
            relevance_terms=["vocaloid"],
            confidence="high",
            need_user_confirm=False,
        )
    )
    assert brief_compatible_with_policy(brief, policy)
    merged = merge_search_keywords(brief, policy, max_queries=4)
    assert merged[:2] == ["Vocaloid 推荐", "虚拟歌手 入坑"]
    blob = " ".join(merged)
    assert any(h in blob for h in ("清单", "汇总", "新发行", "新专辑", "名单"))
    assert "vocaloid" not in merged[2:]

    notes = _items_from_run()
    extra = NoteItem(
        title="本周你该听听这些术力口发行|Vol.11",
        content="栏目定位：每周汇总 Bandcamp、Soundcloud 泛Vocaloid 新专辑与EP。",
        likes=30,
        comments=2,
        favorites=4,
        url="https://weekly.example/vol11",
    )
    pool = notes[:6] + [extra]
    off, _ = deeprank_select(pool, topic_words=[], target_count=8)
    on, _ = deeprank_select(pool, topic_words=[], target_count=8, retrieval_policy=policy)
    off_urls = [n.url for n in off]
    on_urls = [n.url for n in on]
    assert extra.url in on_urls
    # 周刊汇总在有卡时应比无卡更靠前（材料层：标题/正文含新发行清单）
    if extra.url in off_urls:
        assert on_urls.index(extra.url) <= off_urls.index(extra.url)


def test_replay_counterexample_workplace_not_hijacked():
    _rec, policy = _load_policy()
    brief = ResearchBrief.model_validate(
        dict(
            status="ready",
            subject="职场新人怎么选实习",
            task_goal="实习避坑",
            domain="职场",
            search_keywords=["职场新人 实习", "校招 避坑"],
            aliases=["职场"],
            relevance_terms=["实习"],
            confidence="high",
            need_user_confirm=False,
        )
    )
    assert brief_compatible_with_policy(brief, policy) is False
    assert merge_search_keywords(brief, policy) == ["职场新人 实习", "校招 避坑"]
    work = NoteItem(
        title="职场新人实习怎么避坑",
        content="校招实习选择与部门匹配，不要只看大厂名头。",
        likes=80,
        comments=9,
        favorites=12,
        url="https://work.example/intern",
    )
    decoy = NoteItem(
        title="本周术力口新发行 Bandcamp",
        content="泛Vocaloid 当周新专清单",
        likes=5000,
        comments=40,
        favorites=80,
        url="https://weekly.example/decoy",
    )
    off, _ = deeprank_select([work, decoy], topic_words=["实习"], target_count=5)
    on, _ = deeprank_select(
        [work, decoy], topic_words=["实习"], target_count=5, retrieval_policy=policy
    )
    # 不兼容时 crawler 会丢掉 policy；此处直接传入也应不删用户材料
    assert work.url in [n.url for n in off] and work.url in [n.url for n in on]


def test_replay_roster_intent_third_research_goal():
    """意图 3：按创作者名单组织推介（领域匹配，问法不同于周刊汇总）。"""
    rec, policy = _load_policy()
    brief = ResearchBrief.model_validate(
        dict(
            status="ready",
            subject="按创作者名单找泛Vocaloid 新专推介",
            task_goal="收集以制作人/歌姬名单组织的发行介绍",
            search_keywords=["Vocaloid 制作人 推荐", "虚拟歌姬 新专"],
            aliases=["制作人名单"],
            relevance_terms=["vocaloid", "制作人"],
            confidence="high",
            need_user_confirm=False,
        )
    )
    assert brief_compatible_with_policy(brief, policy)
    merged = merge_search_keywords(brief, policy, max_queries=4)
    assert merged[0] == "Vocaloid 制作人 推荐"
    assert any(h in " ".join(merged) for h in ("名单", "清单", "新发行", "新专辑", "汇总"))
    roster = NoteItem(
        title="本周术力口发行名单：namitape / 几位制作人",
        content="按创作者名义罗列 Bandcamp、Soundcloud 泛Vocaloid 新专辑。",
        likes=25,
        comments=1,
        favorites=2,
        url="https://weekly.example/roster",
    )
    viral_offtopic = NoteItem(
        title="今日份emo碎碎念没有信息量",
        content="就是心情不好想发一下。",
        likes=12000,
        comments=80,
        favorites=90,
        url="https://emo.example/vent",
    )
    off, _ = deeprank_select([viral_offtopic, roster], topic_words=[], target_count=5)
    on, _ = deeprank_select(
        [viral_offtopic, roster], topic_words=[], target_count=5, retrieval_policy=policy
    )
    assert off[0].url == viral_offtopic.url
    assert on[0].url == roster.url
    assert {n.url for n in on} == {n.url for n in off}


def test_live_v1_does_not_invent_comment_trends():
    rec, policy = _load_policy()
    assert rec.collection.comments_ok == 0
    assert rec.version == 1
    assert rec.profile_id == "36b312779e134a40908cc944f7e7a9e4"
    blob = " ".join(policy.query_expansions)
    assert "读者投稿乐评" not in blob
    assert "讨论趋势" not in blob
    assert all("读者" not in t for t in policy.query_expansions)
    assert "comments_ok=0" in policy.notes


def test_replay_prerank_order_shifts_on_compatible_pool():
    _rec, policy = _load_policy()
    cards = [
        CandidateCard(
            url="u-game",
            keyword="v",
            title="初音未来缤纷舞台11月活动预览",
            list_likes=8000,
        ),
        CandidateCard(
            url="u-week",
            keyword="v",
            title="本周术力口新发行 Bandcamp 汇总",
            list_likes=40,
        ),
        CandidateCard(
            url="u-emo",
            keyword="v",
            title="今天心情不好纯发泄",
            list_likes=9000,
        ),
    ]
    off = prerank_candidates(list(cards), top_k=3, topic_words=["vocaloid"])
    on = prerank_candidates(
        list(cards), top_k=3, topic_words=["vocaloid"], retrieval_policy=policy
    )
    assert [c.url for c in off] != [c.url for c in on] or on[0].url == "u-week"
    assert on[0].url == "u-week"
    assert {c.url for c in on} == {c.url for c in off}
