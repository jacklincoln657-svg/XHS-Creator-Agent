"""步骤 6：V-1~V-5 离线验收（DeepRank 准入 + M11 取舍成对验证）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import NoteItem
from app.services.content_opportunity import (
    ContentOpportunity,
    EvidenceRef,
    OpportunityPack,
    _apply_evidence_value_filter,
)
from app.services.research.deeprank import reject_reason


def _long_body(seed: str, *, n: int = 320) -> str:
    return (seed + "。") * max(1, n // max(len(seed) + 1, 1))


def test_v1_generic_relevance_long_body_not_rejected_by_anchor_miss():
    """V-1：锚点整串不可命中 + 全泛词 relevance → 长文不再因缺少主题锚点被拒。"""
    note = NoteItem(
        title="新专预告",
        content=_long_body("本周五即将发布的新专辑与发行安排"),
        likes=10,
        comments=2,
        favorites=1,
    )
    reason = reject_reason(
        note,
        topic_words=[],
        min_comments=0,
        exclude_terms=[],
        anchor_terms=["创作者名单", "专辑清单"],
        relevance_terms=["专辑", "发行"],
    )
    assert reason is None


def test_v2_offtopic_long_passes_deeprank_but_m11_drops_evidence():
    """V-2：泛词长文可过 DeepRank，但 M11 value=none → 不得成为选题证据。"""
    note = NoteItem(
        title="娱乐八卦长文",
        content=_long_body("今天聊发行和专辑周边八卦完全无关任务"),
        likes=50,
        comments=5,
        favorites=3,
    )
    assert (
        reject_reason(
            note,
            topic_words=[],
            min_comments=0,
            anchor_terms=["创作者名单"],
            relevance_terms=["专辑", "发行"],
        )
        is None
    )

    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="跑题候选",
            audience_need="无",
            evidence=[
                EvidenceRef(
                    "off1",
                    "娱乐八卦长文",
                    "body",
                    "今天聊发行和专辑周边八卦",
                    evidence_id="E1",
                )
            ],
        )
    ]
    kept = _apply_evidence_value_filter(
        opps, pack=pack, value_by_id={"E1": "none"}
    )
    assert kept == []


def test_v3_tag_post_passes_deeprank_but_cannot_support_opportunity():
    """V-3：44 字标签帖可过 DeepRank（锚点命中），M11 判 none → 不支撑候选。"""
    body = "鹿佃KANO信息可视化设计 #鹿乃 #设计 #标签堆砌完"
    assert len(body) < 280
    note = NoteItem(title="标签帖", content=body, likes=1, comments=0, favorites=0)
    assert (
        reject_reason(
            note,
            topic_words=[],
            min_comments=0,
            anchor_terms=["鹿乃", "KANO"],
            relevance_terms=["鹿乃"],
        )
        is None
    )

    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="标签撑起的假角度",
            audience_need="无",
            evidence=[
                EvidenceRef("tag1", "标签帖", "body", body, evidence_id="E9")
            ],
        )
    ]
    assert _apply_evidence_value_filter(opps, pack=pack, value_by_id={"E9": "none"}) == []


def test_v4_experience_without_song_title_kept_as_supporting_or_direct():
    """V-4：无具体曲名的听众体验 → supporting/direct 仍保留，不得被误删。"""
    pack = OpportunityPack()
    opps = [
        ContentOpportunity(
            title="现场共鸣",
            audience_need="想感受气氛",
            claim_type="interpretation",
            evidence=[
                EvidenceRef(
                    "repo1",
                    "现场 repo",
                    "body",
                    "等车时哼歌识曲，一半的歌不认识但还是哭了",
                    evidence_id="E4",
                ),
                EvidenceRef(
                    "repo1",
                    "现场 repo",
                    "comment",
                    "偷偷抹泪太真实了",
                    evidence_id="E5",
                ),
            ],
        )
    ]
    kept = _apply_evidence_value_filter(
        opps,
        pack=pack,
        value_by_id={"E4": "direct", "E5": "supporting"},
    )
    assert len(kept) == 1
    assert len(kept[0].evidence) == 2
    texts = " ".join(e.text for e in kept[0].evidence)
    assert "哼歌识曲" in texts
    assert "抹泪" in texts


def test_v5_ad_and_normal_anchor_unchanged():
    """V-5：广告词仍拒；正常锚点命中仍通过。"""
    ad = NoteItem(
        title="商单合作",
        content="品牌合作投放广告请私信",
        likes=100,
        comments=10,
        favorites=10,
    )
    assert reject_reason(ad, topic_words=["护肤"], min_comments=0) is not None

    ok = NoteItem(
        title="护肤心得",
        content="用了一个月护肤真实分享" + ("细节" * 40),
        likes=20,
        comments=3,
        favorites=2,
    )
    assert (
        reject_reason(
            ok,
            topic_words=["护肤"],
            min_comments=0,
            anchor_terms=["护肤"],
            relevance_terms=["护肤"],
        )
        is None
    )
