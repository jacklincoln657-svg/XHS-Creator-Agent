"""P2 补充：证据核验与候选可信度。"""

from __future__ import annotations

from app.models.module_b_analysis import CrossWorkObservation, EvidenceRef
from app.models.own_account import OwnCommentRecord, OwnWorkRecord
from app.services.module_b_analysis_service import _candidates_from_cross
from app.services.module_b_analysis_service import _analyze_one_note
from app.services.module_b_evidence import (
    _canon_body_excerpt,
    filter_valid_note_ids,
    verify_evidence_list,
    verify_raw_evidence,
)


def _work(
    nid: str,
    body: str,
    comments: list[tuple[str, str, bool]] | None = None,
) -> OwnWorkRecord:
    """comments: (comment_id, text, attribution_ok)"""
    rows = []
    for cid, text, ok in comments or []:
        rows.append(
            OwnCommentRecord(
                note_id=nid,
                comment_id=cid,
                text=text,
                attribution_ok=ok,
            )
        )
    return OwnWorkRecord(
        note_id=nid,
        title="t",
        content=body,
        body_status="success",
        comments_status="success",
        comments=rows,
        comments_count_fetched=len(rows),
    )


N1 = "aaaaaaaaaaaaaaaa"
N2 = "bbbbbbbbbbbbbbbb"
N3 = "cccccccccccccccc"


def _sample_works():
    return [
        _work(N1, "正文甲：推荐历史书阅读方法", [("c1", "同感这本书太难了", True)]),
        _work(N2, "正文乙：另一本史书读后感", [("c2", "求细分方向书单", True)]),
        _work(N3, "正文丙：阅读笔记", [("c3", "收藏了", True), ("c4", "脏数据", False)]),
    ]


def test_valid_note_and_real_comment_passes():
    works = _sample_works()
    allowed = {N1, N2, N3}
    ref, err = verify_raw_evidence(
        {"note_id": N1, "kind": "comment", "excerpt": "同感这本书", "comment_id": "c1"},
        works=works,
        allowed_note_ids=allowed,
    )
    assert err is None and ref is not None
    assert ref.verified and ref.kind == "comment" and ref.comment_id == "c1"
    assert ref.source == "opencli_comments"
    assert "同感这本书太难了" in ref.excerpt


def test_reject_note_id_not_in_dataset():
    works = _sample_works()
    allowed = {N1, N2, N3}
    ref, err = verify_raw_evidence(
        {"note_id": "zzzzzzzzzzzzzzzz", "kind": "comment", "excerpt": "同感这本书"},
        works=works,
        allowed_note_ids=allowed,
    )
    assert ref is None and err == "note_id_not_in_sample"
    ok, bad = filter_valid_note_ids([N1, "zzzzzzzzzzzzzzzz", N2], allowed)
    assert ok == [N1, N2] and bad == ["zzzzzzzzzzzzzzzz"]


def test_reject_fabricated_excerpt():
    works = _sample_works()
    allowed = {N1, N2, N3}
    ref, err = verify_raw_evidence(
        {"note_id": N1, "kind": "comment", "excerpt": "这段评论根本不存在于原文"},
        works=works,
        allowed_note_ids=allowed,
    )
    assert ref is None
    assert err in ("comment_excerpt_not_found", "excerpt_not_found", "body_excerpt_not_found")


def test_reject_excerpt_from_wrong_note():
    works = _sample_works()
    allowed = {N1, N2, N3}
    # N2 的评论挂到 N1
    ref, err = verify_raw_evidence(
        {"note_id": N1, "kind": "comment", "excerpt": "求细分方向书单"},
        works=works,
        allowed_note_ids=allowed,
    )
    assert ref is None


def test_body_mislabeled_as_comment_is_corrected_or_accepted_as_body():
    works = _sample_works()
    allowed = {N1, N2, N3}
    ref, err = verify_raw_evidence(
        {"note_id": N1, "kind": "comment", "excerpt": "推荐历史书阅读方法"},
        works=works,
        allowed_note_ids=allowed,
    )
    assert err is None and ref is not None
    assert ref.kind == "body" and ref.source == "opencli_note" and ref.verified


def test_reject_attribution_false_comment():
    works = _sample_works()
    allowed = {N1, N2, N3}
    ref, err = verify_raw_evidence(
        {"note_id": N3, "kind": "comment", "excerpt": "脏数据", "comment_id": "c4"},
        works=works,
        allowed_note_ids=allowed,
    )
    assert ref is None


def test_string_excerpt_without_note_id_not_assigned_to_first():
    works = _sample_works()
    allowed = {N1, N2, N3}
    # 虚构字符串：不能落到第一篇
    ref, err = verify_raw_evidence(
        "完全虚构的跨作品摘录XYZ",
        works=works,
        allowed_note_ids=allowed,
    )
    assert ref is None and err == "unlocated_or_ambiguous_excerpt"

    # 唯一定位时可过
    ref2, err2 = verify_raw_evidence(
        "求细分方向书单",
        works=works,
        allowed_note_ids=allowed,
    )
    assert err2 is None and ref2 is not None
    assert ref2.note_id == N2


def test_candidates_do_not_pad_unrelated_evidence():
    works = _sample_works()
    # 观察声称两篇，但支持证据为空 → 不得补齐任意评论
    cross = [
        CrossWorkObservation(
            observation="读者都喜欢难书",
            note_ids=[N1, N2],
            supporting_evidence=[],
            kind="observation",
        )
    ]
    assert _candidates_from_cross(cross, works) == []


def test_candidates_reject_when_all_supports_fail_verification():
    works = _sample_works()
    cross = [
        CrossWorkObservation(
            observation="读者都喜欢难书",
            note_ids=[N1, N2],
            supporting_evidence=[
                EvidenceRef(
                    note_id=N1,
                    kind="comment",
                    excerpt="虚构评论内容不会命中",
                    source="opencli_comments",
                    verified=False,
                )
            ],
            kind="observation",
        )
    ]
    assert _candidates_from_cross(cross, works) == []


def test_candidates_keep_real_counter_evidence():
    works = _sample_works()
    cross = [
        CrossWorkObservation(
            observation="多篇都在讨论书单难度",
            note_ids=[N1, N2],
            supporting_evidence=[
                EvidenceRef(
                    note_id=N1,
                    kind="comment",
                    comment_id="c1",
                    excerpt="同感这本书太难了",
                    source="opencli_comments",
                    verified=True,
                ),
                EvidenceRef(
                    note_id=N2,
                    kind="comment",
                    comment_id="c2",
                    excerpt="求细分方向书单",
                    source="opencli_comments",
                    verified=True,
                ),
            ],
            counter_evidence=[
                EvidenceRef(
                    note_id=N3,
                    kind="comment",
                    comment_id="c3",
                    excerpt="收藏了",
                    source="opencli_comments",
                    verified=True,
                )
            ],
            kind="observation",
        )
    ]
    # counter 的 note N3 不在 obs.note_ids → 会被候选过滤掉（归属观察作品列表）
    # 改为反例也在 note_ids 内
    cross[0].note_ids = [N1, N2, N3]
    cands = _candidates_from_cross(cross, works)
    assert len(cands) == 1
    assert len(cands[0].counter_evidence) >= 1
    assert cands[0].confidence == "low"  # 有反例不得抬升
    assert all(e.verified for e in cands[0].supporting_evidence)


def test_reject_synthetic_in_evidence_list():
    works = _sample_works()
    allowed = {N1, N2, N3}
    ok, rejects = verify_evidence_list(
        [
            {
                "note_id": N1,
                "kind": "comment",
                "excerpt": "同感这本书",
                "source": "SYNTHETIC",
            }
        ],
        works=works,
        allowed_note_ids=allowed,
    )
    assert ok == []
    assert "synthetic_source" in rejects


def test_insufficient_observation_not_candidate():
    works = _sample_works()
    cross = [
        CrossWorkObservation(
            observation="证据不足以形成可靠跨作品规律：样本太少",
            note_ids=[N1, N2, N3],
            supporting_evidence=[
                EvidenceRef(
                    note_id=N1,
                    kind="comment",
                    excerpt="同感这本书太难了",
                    source="opencli_comments",
                    verified=True,
                )
            ],
            kind="observation",
            unverifiable=False,
        )
    ]
    assert _candidates_from_cross(cross, works) == []


def test_unverifiable_observation_skipped_for_candidates():
    works = _sample_works()
    cross = [
        CrossWorkObservation(
            observation="看似有规律",
            note_ids=[N1, N2],
            supporting_evidence=[],
            kind="observation",
            unverifiable=True,
        )
    ]
    assert _candidates_from_cross(cross, works) == []


def test_body_excerpt_after_char_220_preserves_actual_slice():
    """摘录在正文 220 字之后：核验保存的必须是对应原文片段，不是开头。"""
    prefix = "前缀填充文字。" * 50  # 远超 220
    marker = "这段位于后部的关键句必须被保留为证据"
    body = prefix + marker + "。结尾。"
    assert len(prefix) > 220
    works = [_work(N1, body, [("c1", "无关评论", True)])]
    allowed = {N1}
    ref, err = verify_raw_evidence(
        {"note_id": N1, "kind": "body", "excerpt": marker},
        works=works,
        allowed_note_ids=allowed,
    )
    assert err is None and ref is not None
    assert ref.verified and ref.kind == "body"
    assert marker in ref.excerpt
    assert not ref.excerpt.startswith("前缀填充")
    # 直接函数
    canon = _canon_body_excerpt(body, marker)
    assert canon is not None and marker in canon


def test_canon_rejects_when_cannot_restore():
    assert _canon_body_excerpt("短正文", "完全不存在的句子XYZ") is None


def test_single_note_claims_do_not_auto_bind_top_comments(monkeypatch):
    from app.models.schemas import CommentAnalysisSnapshot
    from app.services import module_b_analysis_service as svc

    def fake_analyze(comments, *, note_title="", max_comments=50, temperature=0.2):
        return CommentAnalysisSnapshot(
            discussion_topic="讨论书单",
            consensus="读者普遍认同该书值得读",
            controversy="有人觉得太难",
            audience_dislikes="无有效信息",
            core_viewpoints=["补充了阅读节奏经验"],
            sentiment_trend="友好探讨",
            golden_quotes=[],
        )

    monkeypatch.setattr(svc, "analyze_comments", fake_analyze)
    work = _work(
        N1,
        "正文推荐历史书",
        [
            ("c1", "今天天气不错", True),  # 与「值得读」无关
            ("c2", "求链接", True),
        ],
    )
    out = _analyze_one_note(work, max_comments_for_llm=10)
    assert out.status == "success"
    assert out.claims
    for cl in out.claims:
        assert cl.evidence == []
        assert "不是本条 claim 的支持证据" in cl.conclusion_boundary
    assert out.sample_comments
    assert all(c.verified for c in out.sample_comments)
    assert out.evidence == []


def test_normal_verified_path_still_builds_candidate():
    works = _sample_works()
    cross = [
        CrossWorkObservation(
            observation="两篇都在讨论书单与难度",
            note_ids=[N1, N2],
            supporting_evidence=[
                {
                    "note_id": N1,
                    "kind": "comment",
                    "comment_id": "c1",
                    "excerpt": "同感这本书太难了",
                },
                {
                    "note_id": N2,
                    "kind": "comment",
                    "comment_id": "c2",
                    "excerpt": "求细分方向书单",
                },
            ],
            kind="observation",
        )
    ]
    # 先模拟 LLM 后已经是 raw dict 列表时，候选路径会再 verify
    # CrossWorkObservation 需要 EvidenceRef；这里直接用已核验 refs
    ok, _ = verify_evidence_list(
        cross[0].supporting_evidence,
        works=works,
        allowed_note_ids={N1, N2, N3},
    )
    cross[0].supporting_evidence = ok
    cands = _candidates_from_cross(cross, works)
    assert len(cands) == 1
    assert len(cands[0].supporting_evidence) == 2
    assert {e.note_id for e in cands[0].supporting_evidence} == {N1, N2}
