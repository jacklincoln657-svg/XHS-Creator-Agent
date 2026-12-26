"""P2：门禁、SYNTHETIC 隔离、跨作品门槛、候选不落正式记忆。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.models.own_account import (
    AccountPerformanceDataset,
    OwnAccountBuildRequest,
    OwnCommentRecord,
    OwnWorkRecord,
    SourcedMetric,
)
from app.models.module_b_analysis import ModuleBAnalyzeRequest
from app.services import own_account_dataset_service as dsvc
from app.services import own_account_store as store
from app.services.module_b_corpus_gate import (
    evaluate_corpus_gate,
    strip_synthetic_from_evidence_metrics,
)
from app.services.module_b_analysis_service import (
    _candidates_from_cross,
    _assert_no_synthetic_in_refs,
)
from app.models.module_b_analysis import CrossWorkObservation, EvidenceRef
from app.services.own_account_synthetic import build_synthetic_creator_row


def test_external_build_blocks_real_creator_and_tags_synthetic(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "OWN_DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(store, "EXTERNAL_DATASETS_DIR", tmp_path / "ext")
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path / "own")

    class Fake:
        async def aclose(self):
            return None

        async def whoami(self):
            return {"username": "林檎", "logged_in": True}

        async def list_public_notes(self, user_id, *, limit=10, note_type=None):
            # ⚠️ **签名对齐生产调用**（`own_account_dataset_service.py:180`）：
            #    生产调 `list_public_notes(user_id, limit=..., note_type=...)`
            #    ⇒ 旧 Fake 只接受 `limit` ⇒ TypeError ⇒ 主页采集失败
            #    ⇒ 无作品 ⇒ 后续断言全错（2026-12-03 修复）。
            return [
                {
                    "id": "aaaaaaaaaaaaaaaa",
                    "title": "读书笔记",
                    "likes": "12",
                    "url": f"https://www.xiaohongshu.com/user/profile/{user_id}/aaaaaaaaaaaaaaaa?xsec_token=T&xsec_source=pc_user",
                }
            ]

        async def fetch_note_author(self, url):
            # ⚠️ 生产会调它回填账号昵称（`own_account_dataset_service.py:351`）
            #    ⇒ Fake 缺这个方法会 AttributeError ⇒ 整批作品丢失。
            return "博主"

        async def list_creator_notes(self, *, limit=10):
            raise AssertionError("external must not call creator-notes")

        async def creator_note_detail(self, note_id):
            raise AssertionError("external must not call creator-note-detail")

        async def fetch_note(self, url):
            return {
                "success": True,
                "title": "读史",
                "content": "今天读了一本历史书推荐给大家",
                "author": "博主",
                "likes": 12,
                "collects": 1,
                "comments": 2,
                "error": None,
            }

        async def fetch_comments(self, url, *, limit=80):
            return {
                "success": True,
                "comments": [{"author": "u", "text": "写得真好", "likes": 1}],
                "error": None,
            }

    req = OwnAccountBuildRequest(
        homepage_url="https://www.xiaohongshu.com/user/profile/5bc28ec73acde70001f24905",
        account_role="external_public",
        max_notes=1,
        comment_limit=10,
    )
    with pytest.raises(ValueError):
        asyncio.run(
            dsvc.build_dataset(
                OwnAccountBuildRequest(
                    homepage_url=req.homepage_url,
                    account_role="external_public",
                    fetch_creator_detail=True,
                ),
                client=Fake(),
                pause_sec=0,
            )
        )

    ds = asyncio.run(dsvc.build_dataset(req, client=Fake(), pause_sec=0))
    assert ds.account_role == "external_public"
    # ⚠️ **语义已更新（2026-12-03 对齐生产代码 `own_account_dataset_service.py:96-98`）**
    #    生产现在从作品作者名回填**真实昵称**，而不是笼统的角色标签
    #    （原注释：「账号昵称：采集时从作品作者名回填（外部账号也能显示真实昵称，
    #    而不是笼统的"外部测试语料"）。采不到时留空，报告层再按角色降级。」）
    assert ds.display_label == "博主"
    assert (tmp_path / "ext" / f"{ds.dataset_id}.json").is_file()
    assert not (tmp_path / "own" / f"{ds.dataset_id}.json").exists()
    syn = [m for m in ds.works[0].metrics if m.source == "SYNTHETIC"]
    assert syn
    assert any(s.source == "SYNTHETIC_creator_notes" for s in ds.source_results)
    assert all(s.source != "creator_notes" for s in ds.source_results)


def test_corpus_gate_thresholds():
    def work(nid, body, comments):
        return OwnWorkRecord(
            note_id=nid,
            title="读历史",
            content=body,
            body_status="success" if body else "failed",
            comments_status="success" if comments else "failed",
            comments=[
                OwnCommentRecord(note_id=nid, text=t, attribution_ok=True)
                for t in comments
            ],
            comments_count_fetched=len(comments),
        )

    ds = AccountPerformanceDataset(
        dataset_id="x",
        run_id="r",
        account_user_id="u",
        account_role="external_public",
        homepage_url="https://www.xiaohongshu.com/user/profile/u",
        works=[
            work("aaaaaaaaaaaaaaaa", "短", []),
        ],
    )
    g = evaluate_corpus_gate(ds)
    assert not g.passed_for_cross_work

    ds.works = [
        work("aaaaaaaaaaaaaaaa", "推荐一本历史书分享阅读", ["同感", "求书单"]),
        work("bbbbbbbbbbbbbbbb", "另一本史书读后感", ["写得好"]),
        work("cccccccccccccccc", "阅读笔记经典文学", ["收藏了"]),
    ]
    g2 = evaluate_corpus_gate(ds)
    assert g2.body_readable >= 3
    assert g2.comments_attributed >= 3
    assert g2.passed_for_cross_work


def test_synthetic_stripped_and_candidates_reject_synthetic_source():
    metrics = [
        SourcedMetric(name="views", value=1, source="SYNTHETIC", presence="present"),
        SourcedMetric(name="likes", value=2, source="public_homepage", presence="present"),
    ]
    kept = strip_synthetic_from_evidence_metrics(metrics)
    assert len(kept) == 1 and kept[0].source == "public_homepage"

    with pytest.raises(ValueError):
        _assert_no_synthetic_in_refs(
            [EvidenceRef(note_id="a", excerpt="x", source="SYNTHETIC")]
        )

    cross = [
        CrossWorkObservation(
            observation="多篇都在讨论选书理由",
            note_ids=["aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"],
            supporting_evidence=[
                EvidenceRef(
                    note_id="aaaaaaaaaaaaaaaa",
                    kind="comment",
                    excerpt="同感这本书值得读",
                    source="opencli_comments",
                    verified=True,
                ),
                EvidenceRef(
                    note_id="bbbbbbbbbbbbbbbb",
                    kind="comment",
                    excerpt="另一本也在讨论选书",
                    source="opencli_comments",
                    verified=True,
                ),
            ],
            kind="observation",
        )
    ]
    works = [
        OwnWorkRecord(
            note_id="aaaaaaaaaaaaaaaa",
            content="读历史分享",
            body_status="success",
            comments=[
                OwnCommentRecord(
                    note_id="aaaaaaaaaaaaaaaa",
                    text="同感这本书值得读",
                    attribution_ok=True,
                )
            ],
        ),
        OwnWorkRecord(
            note_id="bbbbbbbbbbbbbbbb",
            content="另一本",
            body_status="success",
            comments=[
                OwnCommentRecord(
                    note_id="bbbbbbbbbbbbbbbb",
                    text="另一本也在讨论选书",
                    attribution_ok=True,
                )
            ],
        ),
    ]
    cands = _candidates_from_cross(cross, works)
    assert cands
    assert cands[0].status == "pending_review"
    assert all(e.source != "SYNTHETIC" for e in cands[0].supporting_evidence)
    assert all(e.verified for e in cands[0].supporting_evidence)


def test_synthetic_fixture_stable():
    a = build_synthetic_creator_row(note_id="aaaaaaaaaaaaaaaa", title="t", public_likes=10)
    b = build_synthetic_creator_row(note_id="aaaaaaaaaaaaaaaa", title="t", public_likes=10)
    assert a["views"] == b["views"]
    assert a["_synthetic"] is True
