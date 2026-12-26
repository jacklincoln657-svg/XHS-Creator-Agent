"""阶段 2：RetrievalPolicy 接线（UNIT_TEST / REPLAY，不跑 Playwright）。"""

from __future__ import annotations

from pathlib import Path

from app.models.schemas import (
    CollectionEvidence,
    CreatorReferenceProfile,
    CreatorSampleRef,
    NoteItem,
    ResearchBrief,
    RetrievalPreferences,
    ResearchLensItem,
    SearchCrawlRequest,
)
from app.services.intent_analyzer import apply_brief_keywords_to_request
from app.services.research.deeprank import deeprank_select
from app.services.research.models import CandidateCard
from app.services.research.prerank import prerank_candidates
from app.services.retrieval_policy import (
    brief_compatible_with_policy,
    merge_search_keywords,
    policy_from_profile,
)


def _vocaloid_profile(**kwargs) -> CreatorReferenceProfile:
    data = dict(
        profile_id="p-oto",
        version=1,
        status="confirmed",
        profile_name="术力口周刊参考",
        creator_name="OtoOtoKen",
        homepage_url="https://www.xiaohongshu.com/user/profile/6748a164000000001d02d70a",
        collection=CollectionEvidence(body_ok=6, comments_ok=0, urls_extracted=16),
        samples=[
            CreatorSampleRef(
                note_id="n1",
                url="https://www.xiaohongshu.com/explore/64abc123def4567890abcdef",
                title="本周你该听听这些术力口发行|Vol.3",
                source="homepage_list",
                body_ok=True,
            )
        ],
        research_lens=[
            ResearchLensItem(
                lens="周更发行汇总：Bandcamp/Soundcloud 泛Vocaloid 新专",
                priority="default_primary",
                confidence="high",
            ),
            ResearchLensItem(
                lens="按创作者名单组织推介",
                priority="default_secondary",
                confidence="medium",
            ),
            ResearchLensItem(
                lens="纯情绪发泄无信息增量",
                priority="default_avoid",
                confidence="low",
            ),
        ],
        retrieval_preferences=RetrievalPreferences(
            keyword_expansions=["术力口", "vocaloid", "Bandcamp", "新发行", "EP"],
            preferred_materials=["当周新发行清单"],
            ranking_signals=["当周新发行时效性", "泛Vocaloid"],
            demote_when=["非新发行", "游戏活动预告"],
            hard_excludes=["把外部评论写成自有受众记忆"],
        ),
        recurring_topics=["每周泛Vocaloid新发行"],
        content_types=["周更栏目"],
        overall_confidence="medium",
        discussion_signals={
            "recurring_topics": ["不该进检索的读者偏好"],
            "limitations": "外部账号评论不得当作自有受众记忆",
        },
    )
    data.update(kwargs)
    return CreatorReferenceProfile.model_validate(data)


def _brief(**kwargs) -> ResearchBrief:
    base = dict(
        status="ready",
        subject="泛Vocaloid 本周新发行",
        task_goal="找发行汇总向材料",
        domain="音乐",
        search_keywords=["Vocaloid 推荐", "虚拟歌手 入坑"],
        aliases=["虚拟歌手"],
        relevance_terms=["vocaloid"],
        exclude_terms=[],
        confidence="high",
        need_user_confirm=False,
    )
    base.update(kwargs)
    return ResearchBrief.model_validate(base)


def test_comments_zero_not_in_expansions():
    p = policy_from_profile(_vocaloid_profile())
    assert p.source_comments_ok == 0
    assert "不该进检索的读者偏好" not in p.query_expansions
    assert "comments_ok=0" in p.notes


def test_missing_preferences_still_builds():
    p = policy_from_profile(
        _vocaloid_profile(
            retrieval_preferences=RetrievalPreferences(),
            research_lens=[],
            recurring_topics=[],
        )
    )
    assert p.query_expansions == []
    assert p.allow_ranking_bias is True
    assert merge_search_keywords(_brief(), p) == list(_brief().search_keywords)


def test_low_confidence_keeps_weaker_bias():
    p = policy_from_profile(_vocaloid_profile(overall_confidence="low"))
    assert p.allow_query_expansion is True
    merged = merge_search_keywords(_brief(), p)
    assert merged[:2] == list(_brief().search_keywords)
    assert len(merged) <= 4


def test_no_policy_keeps_brief_keywords():
    brief = _brief()
    assert merge_search_keywords(brief, None) == list(brief.search_keywords)


def test_matched_intent_appends_expansions_after_brief():
    brief = _brief()
    policy = policy_from_profile(_vocaloid_profile())
    merged = merge_search_keywords(brief, policy, max_queries=4)
    assert merged[:2] == list(brief.search_keywords)
    extra = merged[2:]
    assert extra, "有卡时应追加完整查询"
    assert all(" " in q or any(h in q for h in ("清单", "汇总", "新发行", "新专辑", "名单")) for q in extra)
    assert "vocaloid" not in extra
    assert brief_compatible_with_policy(brief, policy) is True


def test_user_goal_not_overridden_by_unrelated_profile():
    brief = _brief(
        subject="职场新人怎么选实习",
        task_goal="实习避坑",
        domain="职场",
        search_keywords=["职场新人 实习", "校招 避坑"],
        aliases=["职场"],
        relevance_terms=["实习"],
    )
    policy = policy_from_profile(_vocaloid_profile())
    assert brief_compatible_with_policy(brief, policy) is False
    merged = merge_search_keywords(brief, policy)
    assert merged == list(brief.search_keywords)
    assert "术力口" not in merged


def test_exclude_terms_block_policy_expansion():
    brief = _brief(exclude_terms=["术力口"])
    policy = policy_from_profile(_vocaloid_profile())
    merged = merge_search_keywords(brief, policy, max_queries=4)
    assert not any("术力口" in q for q in merged)
    assert merged[0] == "Vocaloid 推荐"


def test_unknown_confidence_disables_bias():
    policy = policy_from_profile(_vocaloid_profile(overall_confidence="unknown"))
    assert policy.allow_query_expansion is False
    assert policy.allow_ranking_bias is False
    brief = _brief()
    assert merge_search_keywords(brief, policy) == list(brief.search_keywords)


def test_prerank_unchanged_without_policy():
    cards = [
        CandidateCard(url="https://x/1", keyword="a", title="护肤心得", list_likes=10),
        CandidateCard(url="https://x/2", keyword="a", title="其他", list_likes=9),
    ]
    a = prerank_candidates(cards, top_k=2, topic_words=["护肤"])
    b = prerank_candidates(cards, top_k=2, topic_words=["护肤"], retrieval_policy=None)
    assert [c.url for c in a] == [c.url for c in b]


def test_prerank_and_deeprank_policy_rerank_not_hard_drop():
    policy = policy_from_profile(_vocaloid_profile())
    cards = [
        CandidateCard(url="https://x/game", keyword="a", title="缤纷舞台游戏活动预告", list_likes=99),
        CandidateCard(url="https://x/week", keyword="a", title="本周术力口新发行 Bandcamp 汇总", list_likes=10),
    ]
    ranked = prerank_candidates(cards, top_k=2, topic_words=[], retrieval_policy=policy)
    assert ranked[0].url == "https://x/week"
    notes = [
        NoteItem(
            title="缤纷舞台游戏活动预告",
            content="PJSK 活动一览",
            likes=9000,
            comments=10,
            favorites=10,
            url="g",
        ),
        NoteItem(
            title="本周术力口新发行汇总",
            content="Bandcamp 与 Soundcloud 泛Vocaloid 当周新专清单",
            likes=20,
            comments=1,
            favorites=1,
            url="w",
        ),
    ]
    accepted, rejects = deeprank_select(
        notes,
        topic_words=[],
        target_count=10,
        retrieval_policy=policy,
    )
    assert {n.url for n in accepted} == {"g", "w"}
    assert accepted[0].url == "w"
    assert not any("参考" in r for r in rejects)


def test_missing_profile_id_is_noop(monkeypatch):
    from app.services import retrieval_policy as rp

    monkeypatch.setattr(rp, "resolve_policy", lambda req: None)
    brief = _brief()
    req = SearchCrawlRequest(
        keywords=["x"],
        research_brief=brief,
        skip_intent_gate=True,
        creator_reference_profile_id="does-not-exist",
    )
    gated = apply_brief_keywords_to_request(req, brief)
    assert list(gated.keywords) == list(brief.search_keywords)


def test_direct_pipeline_does_not_import_policy_into_writer():
    text = Path("app/services/agent_service.py").read_text(encoding="utf-8")
    assert "retrieval_policy" not in text
    assert "CreatorReferenceProfile" not in text
    wr = Path("app/api/routes_content.py").read_text(encoding="utf-8")
    assert "retrieval_policy" not in wr


def test_form_mismatch_not_ranked_above_list_by_domain_tags():
    policy = policy_from_profile(_vocaloid_profile())
    notes = [
        NoteItem(
            title="虚拟歌手主题插画合集",
            content="绘画练习 #vocaloid #术力口 头像与贺图",
            likes=40000,
            comments=80,
            favorites=200,
            url="illust",
        ),
        NoteItem(
            title="本周新发行汇总（创作者名单）",
            content="按创作者名义罗列当周新专辑与EP清单。",
            likes=18,
            comments=1,
            favorites=2,
            url="digest",
        ),
        NoteItem(
            title="同城漫展初宣",
            content="only展定档通知，摊位招募。#vocaloid",
            likes=200,
            comments=10,
            favorites=20,
            url="expo",
        ),
    ]
    accepted, _ = deeprank_select(notes, topic_words=[], target_count=10, retrieval_policy=policy)
    urls = [n.url for n in accepted]
    assert urls[0] == "digest"
    assert set(urls) == {"illust", "digest", "expo"}


def test_policy_delta_isolated_from_relative_base():
    from app.services.retrieval_policy import combine_deeprank_with_policy, deeprank_policy_delta
    from app.services.research.deeprank import deeprank_score

    policy = policy_from_profile(_vocaloid_profile())
    illust = NoteItem(
        title="虚拟歌手插画",
        content="绘画 #vocaloid",
        likes=9000,
        url="i",
    )
    digest = NoteItem(
        title="当周新发行清单",
        content="创作者名单与专辑名",
        likes=20,
        url="d",
    )
    b_i = deeprank_score(illust)
    b_d = deeprank_score(digest)
    max_b = max(b_i, b_d)
    rel_i = combine_deeprank_with_policy(b_i, 0.0, max_b)
    rel_d = combine_deeprank_with_policy(b_d, 0.0, max_b)
    p_i = deeprank_policy_delta(illust.title, illust.content, policy)
    p_d = deeprank_policy_delta(digest.title, digest.content, policy)
    on_i = combine_deeprank_with_policy(b_i, p_i, max_b)
    on_d = combine_deeprank_with_policy(b_d, p_d, max_b)
    assert rel_i >= rel_d
    assert p_d > p_i
    assert on_d > on_i


def test_editor_and_workbench_pass_reference_id():
    html = Path("static/creator_reference.html").read_text(encoding="utf-8")
    assert "xhs_creator_reference" in html
    js = Path("static/js/topic_research_core.js").read_text(encoding="utf-8")
    assert "creator_reference_profile_id" in js
    from app.models.schemas import CrawlRunCreateRequest

    req = CrawlRunCreateRequest(
        user_query="x",
        creator_reference_profile_id="abc",
        creator_reference_version=1,
    )
    assert req.creator_reference_profile_id == "abc"


# ── 检索词硬边界：两条路径统一截断到 MAX_SEARCH_QUERIES ────────────────


def _req(research_path="creation", **kwargs):
    base = dict(
        keywords=["x"],
        research_brief=_brief(),
        skip_intent_gate=True,
        research_path=research_path,
    )
    base.update(kwargs)
    return SearchCrawlRequest(**base)


def test_insight_keywords_truncated_in_original_order():
    """洞察：5 条 → 只保留前 4 条，顺序与 LLM 给出的角度顺序一致。"""
    kws = ["低谷期 真实经历", "低谷期 心态变化", "怎么走出低谷期", "低谷期 自我调整", "低谷期 恢复"]
    brief = _brief(search_keywords=kws)
    out = apply_brief_keywords_to_request(_req("insight"), brief)
    assert list(out.keywords) == kws[:4]


def test_insight_keywords_dedupe_then_truncate():
    """洞察：空值与重复项先清理，保序去重，再截断。"""
    brief = _brief(search_keywords=[" A ", "B", "", "A", "C", "D", "E"])
    out = apply_brief_keywords_to_request(_req("insight"), brief)
    assert list(out.keywords) == ["A", "B", "C", "D"]


def test_creation_keywords_use_merge_then_truncate():
    """创作：仍由 merge_search_keywords 决定前四条，截断不改变其选择与顺序。"""
    from app.services.retrieval_policy import merge_search_keywords

    kws = ["hanser 代表作", "hanser 推荐", "hanser 入坑", "hanser 翻唱", "hanser 演唱会", "hanser 周边"]
    brief = _brief(search_keywords=kws)
    expected = merge_search_keywords(brief, None, max_queries=4)[:4]
    out = apply_brief_keywords_to_request(_req("creation"), brief)
    assert list(out.keywords) == expected


def test_creation_keywords_under_limit_unchanged():
    """创作：不足 4 条时不应产生任何额外变化。"""
    kws = ["Vocaloid 推荐", "虚拟歌手 入坑"]
    brief = _brief(search_keywords=kws)
    out = apply_brief_keywords_to_request(_req("creation"), brief)
    assert list(out.keywords) == kws
