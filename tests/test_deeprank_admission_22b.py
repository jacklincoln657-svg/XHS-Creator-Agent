"""阶段 2.2-B：DeepRank 准入（UNIT_TEST，不跑采集）。"""

from __future__ import annotations

import json
from pathlib import Path

from app.models.schemas import NoteItem, ResearchBrief
from app.services.creator_reference_store import load_profile
from app.services.research.deeprank import (
    ANCHOR_MISS_SOFT_PASS_MIN_CHARS,
    brief_relevance_signals,
    deeprank_select,
    reject_reason,
)
from app.services.retrieval_policy import form_cues_for, policy_from_profile

ROOT = Path(__file__).resolve().parents[1]
NOTES = ROOT / "data/raw/notes"
PROFILE_ID = "36b312779e134a40908cc944f7e7a9e4"

VOCALOID_BRIEF = ResearchBrief.model_validate(
    dict(
        status="ready",
        subject="本周 Vocaloid / 术力口新发行",
        domain="音乐",
        task_goal="寻找周刊汇总、新专辑和按创作者组织的推荐材料",
        search_keywords=["Vocaloid 新发行", "虚拟歌手 新专辑"],
        aliases=["Vocaloid", "虚拟歌手"],
        relevance_terms=["vocaloid", "发行"],
        exclude_terms=[],
        confidence="high",
        need_user_confirm=False,
        assistant_reply="2.2-B 离线准入 Brief。",
    )
)


def _note_json(prefix: str) -> dict:
    hits = sorted(NOTES.glob(f"{prefix}*.json"))
    assert hits, f"missing note {prefix}"
    return json.loads(hits[0].read_text(encoding="utf-8"))


def _item(prefix: str) -> NoteItem:
    raw = _note_json(prefix)
    meta = raw.get("meta_metrics") or {}
    return NoteItem(
        title=str(raw.get("title") or ""),
        content=str(raw.get("raw_content") or ""),
        likes=int(meta.get("likes") or 0),
        favorites=int(meta.get("collects") or 0),
        comments=int(meta.get("comments") or 0),
        url=str(raw.get("url") or ""),
        keyword_used=str(raw.get("keyword_used") or ""),
    )


def _gate_kwargs(*, with_policy: bool) -> dict:
    sig = brief_relevance_signals(VOCALOID_BRIEF)
    policy = None
    if with_policy:
        rec = load_profile(PROFILE_ID, version=1)
        assert rec is not None
        policy = policy_from_profile(rec)
    return {
        "topic_words": [],
        "relevance_terms": sig["relevance_terms"],
        "exclude_terms": sig["exclude_terms"],
        "anchor_terms": sig["anchors"],
        "retrieval_policy": policy,
        "form_cues": form_cues_for(VOCALOID_BRIEF, policy),
    }


def _reason(note: NoteItem, *, with_policy: bool) -> str | None:
    return reject_reason(note, **_gate_kwargs(with_policy=with_policy))


def test_short_shucun_new_release_digest_admitted_only_with_card():
    """有卡：术曲推荐领域 + 新发行任务可过；无卡不普遍放宽。汇总标签不够。"""
    digest = NoteItem(
        title="本周术曲新发行汇总",
        content="当周新专与创作者名单，按曲目整理可听条目。",
        likes=12,
        comments=1,
        favorites=1,
        url="synth-digest",
    )
    like_table = _item("6ade0310")
    assert _reason(digest, with_policy=True) is None
    assert _reason(digest, with_policy=False) == "缺少主题锚点"
    assert _reason(like_table, with_policy=True) == "缺少主题锚点"
    assert _reason(like_table, with_policy=False) == "缺少主题锚点"


def test_long_generic_release_cannot_soft_pass_domain():
    gem = _item("6ae09dd3")
    emp = _item("6ae134ff")
    assert len(gem.content) >= ANCHOR_MISS_SOFT_PASS_MIN_CHARS
    assert len(emp.content) >= ANCHOR_MISS_SOFT_PASS_MIN_CHARS
    assert "发行" in gem.content or "发行" in gem.title
    assert _reason(gem, with_policy=True) == "缺少主题锚点"
    assert _reason(emp, with_policy=True) == "缺少主题锚点"
    assert _reason(gem, with_policy=False) == "缺少主题锚点"


def test_circle_talk_and_like_table_not_admitted_by_form_or_shulikou():
    """6a85cefb 是圈层负例；喜好表不能因汇总/术曲自动过。"""
    circle = _item("6a85cefb")
    table = _item("6ade0310")
    assert "术力口" in f"{circle.title} {circle.content}"
    assert "汇总" in table.title
    assert _reason(circle, with_policy=True) == "缺少主题锚点"
    assert _reason(table, with_policy=True) == "缺少主题锚点"


def test_form_without_recommendation_domain_rejected():
    short_album = _item("6aca323a")
    gem = _item("6ae09dd3")
    assert _reason(short_album, with_policy=True) == "缺少主题锚点"
    assert _reason(gem, with_policy=True) == "缺少主题锚点"


def test_brief_anchor_materials_still_pass():
    gumi = _item("6ac888bd")
    sohbana = _item("6acc5cd9")
    vsinger = _item("6ac4e618")
    assert _reason(gumi, with_policy=True) is None
    assert _reason(sohbana, with_policy=True) is None
    assert _reason(vsinger, with_policy=True) is None
    assert _reason(gumi, with_policy=False) is None


def test_workplace_brief_not_hijacked_by_shulikou_form():
    body = "几段实习下来信息差极大，没人带教，刚适应业务就要离职换下一段。"
    while len(body) < ANCHOR_MISS_SOFT_PASS_MIN_CHARS:
        body += " 适应期继续踩坑，权限少、已读不回。"
    intern = NoteItem(title="实习比正职更痛苦", content=body, likes=10, comments=2)
    decoy = NoteItem(
        title="汇总：术力口圈子观察",
        content="#术力口 #小鬼很多 #清单",
        likes=80,
        comments=8,
    )
    work_kw = dict(
        topic_words=[],
        anchor_terms=["职场新人", "试用期适应困难"],
        relevance_terms=["适应", "离职", "应届生"],
        retrieval_policy=_gate_kwargs(with_policy=True)["retrieval_policy"],
        form_cues=["汇总", "清单", "新发行"],
    )
    assert reject_reason(intern, **work_kw) is None
    assert reject_reason(decoy, **work_kw) == "缺少主题锚点"


def test_policy_delta_counted_once_per_accepted_note(monkeypatch):
    import app.services.retrieval_policy as rp

    calls = {"n": 0}
    orig = rp.deeprank_policy_delta

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(rp, "deeprank_policy_delta", wrapped)
    policy = _gate_kwargs(with_policy=True)["retrieval_policy"]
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
    accepted, _ = deeprank_select(
        notes, topic_words=[], target_count=10, retrieval_policy=policy
    )
    assert {n.url for n in accepted} == {"g", "w"}
    assert calls["n"] == len(accepted)


def test_select_applies_admission_to_real_notes():
    kwargs = _gate_kwargs(with_policy=True)
    kwargs["target_count"] = 10
    pool = [
        _item("6ade0310"),
        _item("6ae09dd3"),
        _item("6ae134ff"),
        _item("6ac888bd"),
        _item("6acc5cd9"),
        _item("6ac4e618"),
        _item("6aca323a"),
        _item("6a85cefb"),
    ]
    accepted, rejects = deeprank_select(pool, **kwargs)
    titles = {n.title for n in accepted}
    assert "GUMI新声库VOCALOID7 AI Megpoid" in titles
    assert "新专辑记录——49、Sohbana《EPic Justismo》" in titles
    assert "音乐对虚拟歌手应该是最重要的吧…" in titles
    assert "汇总：术曲个人喜好表" not in titles
    assert "邓紫棋新专辑最新消息" not in titles
    assert "当你觉得圈子里小鬼很多时不如看看这几位1" not in titles
    blob = " ".join(rejects)
    assert "缺少主题锚点" in blob
