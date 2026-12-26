"""模块 B 阶段 1：CSV 指标导入 → own Dataset 汇合（UNIT，不爬取）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.models.module_b_analysis import ModuleBAnalyzeRequest
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
    SourcedMetric,
)
from app.services import module_b_analysis_service as ansvc
from app.services import own_account_csv_import as imp
from app.services import own_account_store as store
from app.services.module_b_analysis_store import load_analysis
from app.services.module_b_corpus_gate import is_synthetic_metric, strip_synthetic_from_evidence_metrics
from app.services.own_account_csv_mapping import suggest_mapping

FIXTURE = Path("data/fixtures/module_b/synthetic_creator_metrics_v1.csv")


def _own_ds() -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id="ds_test_own_import",
        run_id="run_test",
        account_user_id="69115cd90000000037030b60",
        account_role="own",
        display_label="自有账号语料",
        homepage_url="https://www.xiaohongshu.com/user/profile/69115cd90000000037030b60",
        status="completed",
        created_at="2026-10-29T00:00:00+00:00",
        updated_at="2026-10-29T00:00:00+00:00",
        works=[
            OwnWorkRecord(
                note_id="6ace039c0000000015009e70",
                title="t-9e70",
                published_at="2026年10月13日",
                public_url=(
                    "https://www.xiaohongshu.com/user/profile/"
                    "69115cd90000000037030b60/6ace039c0000000015009e70?xsec_token=T"
                ),
                content="正文保留-A 读书笔记内容足够长",
                body_status="success",
                comments_status="success",
                comments_count_fetched=1,
                comments=[
                    OwnCommentRecord(
                        note_id="6ace039c0000000015009e70",
                        comment_id="c1",
                        text="写得真好",
                        attribution_ok=True,
                    )
                ],
                metrics=[
                    SourcedMetric(
                        name="likes",
                        value=12.0,
                        source="public_homepage",
                        read_at="t0",
                        presence="present",
                        metric_class="public_engagement",
                    )
                ],
                match_status="MATCHED",
                match_method="note_id",
            ),
            OwnWorkRecord(
                note_id="6ac84fb1000000001a02b3d0",
                title="t-b3d0",
                published_at="2026年10月09日",
                public_url=(
                    "https://www.xiaohongshu.com/user/profile/"
                    "69115cd90000000037030b60/6ac84fb1000000001a02b3d0?xsec_token=T"
                ),
                content="正文保留-B 历史分享",
                body_status="success",
                comments_status="success",
                comments_count_fetched=1,
                comments=[
                    OwnCommentRecord(
                        note_id="6ac84fb1000000001a02b3d0",
                        text="求书单",
                        attribution_ok=True,
                    )
                ],
                metrics=[
                    SourcedMetric(
                        name="likes",
                        value=5.0,
                        source="public_homepage",
                        read_at="t0",
                        presence="present",
                        metric_class="public_engagement",
                    )
                ],
                match_status="MATCHED",
                match_method="note_id",
            ),
        ],
    )


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "OWN_DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(store, "EXTERNAL_DATASETS_DIR", tmp_path / "ext")
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(imp, "PREVIEW_DIR", tmp_path / "previews")
    ds = _own_ds()
    store.save_dataset(ds)
    return ds


def _csv_bytes() -> bytes:
    assert FIXTURE.is_file(), "缺少模拟 CSV fixture"
    return FIXTURE.read_bytes()


def test_suggest_mapping_chinese_headers():
    headers = ["note_id", "观看", "点赞", "评论", "收藏", "涨粉", "分享", "人均观看时长", "统计周期"]
    m = suggest_mapping(headers)
    assert m["note_id"] == "note_id"
    assert m["reads"] == "观看"
    assert m["likes"] == "点赞"
    assert m["comments_count"] == "评论"
    assert m["follower_delta"] == "涨粉"
    assert m["avg_watch_duration"] == "人均观看时长"


def test_reject_external_public_merge(isolated, tmp_path):
    ext = _own_ds()
    ext.dataset_id = "ds_ext"
    ext.account_role = "external_public"
    store.save_dataset(ext)
    with pytest.raises(ValueError, match="external_public"):
        imp.create_preview(
            dataset_id="ds_ext",
            file_name="x.csv",
            raw_bytes=_csv_bytes(),
            declared_origin="synthetic",
        )


def test_preview_and_confirm_merge_preserves_body_comments(isolated):
    body_before = {w.note_id: (w.content, [c.text for c in w.comments]) for w in isolated.works}
    old_metric_count = {w.note_id: len(w.metrics) for w in isolated.works}

    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="synthetic_creator_metrics_v1.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    assert prev.can_confirm
    assert prev.metrics_are_synthetic
    assert prev.match_summary.get("MATCHED", 0) >= 2
    assert prev.match_summary.get("AMBIGUOUS", 0) >= 1
    assert prev.match_summary.get("CREATOR_ONLY", 0) + prev.match_summary.get(
        "UNMATCHED", 0
    ) >= 1

    # note_id / url 匹配存在
    methods = {m.match_method for m in prev.match_preview if m.match_status == "MATCHED"}
    assert "note_id" in methods
    assert "public_url" in methods
    assert any(m.match_status == "AMBIGUOUS" for m in prev.match_preview)

    conf = imp.confirm_import(preview_id=prev.preview_id)
    assert conf.body_comments_preserved
    assert conf.matched_count >= 2
    assert conf.appended_metric_count > 0
    assert conf.performance_comparison_available is False

    ds = store.load_dataset(isolated.dataset_id)
    assert ds is not None
    for w in ds.works:
        assert (w.content, [c.text for c in w.comments]) == body_before[w.note_id]
        assert len(w.metrics) > old_metric_count[w.note_id]
        # 旧 public_engagement 历史仍在
        assert any(m.source == "public_homepage" for m in w.metrics)
        # 新 synthetic 批次已追加
        assert any(
            m.metric_class == "synthetic" and m.import_batch_id == conf.import_batch_id
            for m in w.metrics
        )

    # likes=0 保留为 present 0，不是 missing
    w0 = next(w for w in ds.works if w.note_id.endswith("9e70"))
    zero_likes = [
        m
        for m in w0.metrics
        if m.name == "likes" and m.import_batch_id == conf.import_batch_id
    ]
    assert zero_likes and zero_likes[0].value == 0.0 and zero_likes[0].presence == "present"

    # 第二篇空评论单元格 → missing，不造 0
    w1 = next(w for w in ds.works if w.note_id.endswith("b3d0"))
    cmt_m = [
        m
        for m in w1.metrics
        if m.name == "comments" and m.import_batch_id == conf.import_batch_id
    ]
    assert cmt_m and cmt_m[0].presence == "missing" and cmt_m[0].value is None

    assert ds.metric_import_orphans
    assert any(o.match_status == "AMBIGUOUS" for o in ds.metric_import_orphans)
    assert any(o.match_status in ("CREATOR_ONLY", "UNMATCHED") for o in ds.metric_import_orphans)
    assert ds.import_meta and ds.import_meta.metrics_are_synthetic


def test_duplicate_batch_idempotent(isolated):
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="a.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    c1 = imp.confirm_import(preview_id=prev.preview_id)
    ds1 = store.load_dataset(isolated.dataset_id)
    n1 = sum(len(w.metrics) for w in ds1.works)

    # 同内容新 preview → 同 batch_id → 跳过
    prev2 = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="a.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    assert prev2.import_batch_id == c1.import_batch_id
    c2 = imp.confirm_import(preview_id=prev2.preview_id)
    assert c2.skipped_duplicate_batch is True
    ds2 = store.load_dataset(isolated.dataset_id)
    n2 = sum(len(w.metrics) for w in ds2.works)
    assert n2 == n1


def test_invalid_and_negative_numbers(isolated):
    bad = (
        "note_id,观看,点赞\n"
        "6ace039c0000000015009e70,abc,1\n"
    ).encode("utf-8")
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="bad.csv",
        raw_bytes=bad,
        declared_origin="synthetic",
    )
    assert any(i.code == "invalid_number" for i in prev.issues)
    assert prev.can_confirm is False

    neg = (
        "note_id,观看,点赞\n"
        "6ace039c0000000015009e70,10,-3\n"
    ).encode("utf-8")
    prev2 = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="neg.csv",
        raw_bytes=neg,
        declared_origin="synthetic",
    )
    assert any(i.code == "negative_number" for i in prev2.issues)


def test_missing_identity_column(isolated):
    raw = "观看,点赞\n10,1\n".encode("utf-8")
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="noid.csv",
        raw_bytes=raw,
        declared_origin="synthetic",
    )
    assert prev.missing_required
    assert prev.can_confirm is False


def test_synthetic_does_not_enable_performance_or_leak_to_strip(isolated):
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="a.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    imp.confirm_import(preview_id=prev.preview_id)
    ds = store.load_dataset(isolated.dataset_id)
    assert ds.performance_comparison_available is False
    for w in ds.works:
        kept = strip_synthetic_from_evidence_metrics(w.metrics)
        assert all(not is_synthetic_metric(m) for m in kept)
        assert any(is_synthetic_metric(m) for m in w.metrics)


def test_analysis_consumes_updated_dataset(isolated, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "app.services.module_b_analysis_store.ANALYSIS_DIR", tmp_path / "analyses"
    )

    def fake_analyze(comments, note_title="", max_comments=40):
        from app.models.schemas import CommentAnalysisSnapshot

        return CommentAnalysisSnapshot(
            discussion_topic="读书",
            consensus="认同",
            controversy="无有效信息",
            audience_dislikes="无有效信息",
            core_viewpoints=["观点"],
            sentiment_trend="友好探讨",
        )

    monkeypatch.setattr(ansvc, "analyze_comments", fake_analyze)
    monkeypatch.setattr(ansvc, "_run_cross_work_llm", lambda *a, **k: [])

    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="a.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    imp.confirm_import(preview_id=prev.preview_id)

    run = ansvc.run_analysis(
        ModuleBAnalyzeRequest(
            dataset_id=isolated.dataset_id,
            run_cross_work=False,
            run_candidates=False,
            run_single_semantics=False,
        )
    )
    assert run.dataset_id == isolated.dataset_id
    assert run.performance_comparison_available is False
    assert any("表现对照不可用" in x for x in (run.known_limits or []))
    assert run.single_note
    assert any(s.status == "success" for s in run.single_note)
    loaded = load_analysis(run.analysis_id)
    assert loaded is not None
    assert loaded.dataset_id == isolated.dataset_id


def test_api_preview_confirm_and_capabilities(isolated):
    from app.main import app

    client = TestClient(app)
    files = {"file": ("syn.csv", _csv_bytes(), "text/csv")}
    data = {
        "dataset_id": isolated.dataset_id,
        "declared_origin": "synthetic",
    }
    r = client.post("/api/own-account/imports/preview", data=data, files=files)
    assert r.status_code == 200, r.text
    preview_id = r.json()["preview_id"]
    assert r.json()["can_confirm"] is True

    r2 = client.post(
        "/api/own-account/imports/confirm",
        json={"preview_id": preview_id},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["performance_comparison_available"] is False

    r3 = client.get(f"/api/own-account/datasets/{isolated.dataset_id}/capabilities")
    assert r3.status_code == 200
    assert r3.json()["performance_comparison_available"] is False
    assert r3.json()["account_role"] == "own"


def test_analysis_route_shell_reports_capability(isolated, monkeypatch, tmp_path):
    """分析入口的 shell 也必须带后端判定的表现对照状态。"""
    from app.models.schemas import CommentAnalysisSnapshot
    from app.main import app

    monkeypatch.setattr(
        "app.services.module_b_analysis_store.ANALYSIS_DIR", tmp_path / "analyses"
    )

    def fake_analyze(comments, note_title="", max_comments=40):
        return CommentAnalysisSnapshot(
            discussion_topic="读书",
            consensus="认同",
            controversy="无有效信息",
            audience_dislikes="无有效信息",
            core_viewpoints=["观点"],
            sentiment_trend="友好探讨",
        )

    monkeypatch.setattr(
        "app.services.module_b_analysis_service.analyze_comments", fake_analyze
    )

    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="a.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    imp.confirm_import(preview_id=prev.preview_id)

    client = TestClient(app)
    r = client.post(
        "/api/module-b-analysis/runs",
        json={"dataset_id": isolated.dataset_id, "run_cross_work": False},
    )
    assert r.status_code == 200, r.text
    analysis_id = r.json()["analysis_id"]
    rec = load_analysis(analysis_id)
    assert rec is not None
    assert rec.dataset_id == isolated.dataset_id
    assert rec.performance_comparison_available is False
    assert any("表现对照不可用" in x for x in (rec.known_limits or []))


def test_confirm_fails_leaves_no_partial_when_row_error(isolated, monkeypatch):
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="a.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    # 污染预览行，使确认时触发错误
    blob = imp.load_preview(prev.preview_id)
    blob["rows"][0]["点赞"] = "-9"
    path = imp._preview_path(prev.preview_id)
    path.write_text(json.dumps(blob, ensure_ascii=False), encoding="utf-8")

    before = store.load_dataset(isolated.dataset_id)
    before_dump = before.model_dump(mode="json")
    with pytest.raises(ValueError, match="校验失败"):
        imp.confirm_import(preview_id=prev.preview_id)
    after = store.load_dataset(isolated.dataset_id)
    assert after.model_dump(mode="json") == before_dump


def test_ambiguous_row_not_merged_into_works(isolated):
    """标题候选歧义：只进 orphans，不得写入任何作品指标。"""
    raw = (
        "note_id,title,published_at,观看,点赞\n"
        ",t-9e70,2026年10月13日,100,3\n"
    ).encode("utf-8")
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="amb.csv",
        raw_bytes=raw,
        declared_origin="synthetic",
    )
    assert any(m.match_status == "AMBIGUOUS" for m in prev.match_preview)
    conf = imp.confirm_import(preview_id=prev.preview_id)
    assert conf.matched_count == 0
    assert conf.ambiguous_count >= 1
    assert conf.appended_metric_count == 0

    ds = store.load_dataset(isolated.dataset_id)
    for w in ds.works:
        assert all(
            m.import_batch_id != conf.import_batch_id for m in w.metrics
        )
    assert any(o.match_status == "AMBIGUOUS" for o in ds.metric_import_orphans)


def test_creator_export_unverified_enables_performance_but_marked(isolated):
    """真实来源声明：metric_class=creator_backend → 表现对照可用（后端判定）。"""
    raw = (
        "note_id,观看,点赞\n"
        "6ace039c0000000015009e70,1000,20\n"
    ).encode("utf-8")
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="real.csv",
        raw_bytes=raw,
        declared_origin="creator_export_unverified",
    )
    conf = imp.confirm_import(preview_id=prev.preview_id)
    assert conf.performance_comparison_available is True
    ds = store.load_dataset(isolated.dataset_id)
    assert ds.performance_comparison_available is True
    w = ds.works[0]
    new_m = [m for m in w.metrics if m.import_batch_id == conf.import_batch_id]
    assert new_m and all(m.metric_class == "creator_backend" for m in new_m)
    assert any("未验证" in x or "格式兼容" in x for x in ds.known_limits)


def test_candidates_never_carry_synthetic_metric_evidence(isolated, monkeypatch):
    """synthetic 指标不得成为真实经营经验候选的证据。"""
    prev = imp.create_preview(
        dataset_id=isolated.dataset_id,
        file_name="a.csv",
        raw_bytes=_csv_bytes(),
        declared_origin="synthetic",
    )
    imp.confirm_import(preview_id=prev.preview_id)
    ds = store.load_dataset(isolated.dataset_id)

    from app.models.module_b_analysis import CrossWorkObservation, EvidenceRef

    obs = CrossWorkObservation(
        observation="测试观察",
        note_ids=[w.note_id for w in ds.works],
        supporting_evidence=[
            EvidenceRef(
                note_id=ds.works[0].note_id,
                kind="comment",
                excerpt="写得真好",
                source="SYNTHETIC:csv_import:batch_x",
                verified=True,
            )
        ],
        kind="observation",
    )
    cands = ansvc._candidates_from_cross([obs], ds.works)
    assert cands == [] or all(
        all("SYNTHETIC" not in (e.source or "").upper() for e in c.supporting_evidence)
        for c in cands
    )
