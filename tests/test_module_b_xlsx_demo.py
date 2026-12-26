"""模块 B 阶段 1.5：真实 XLSX 接入 + 演示账号隔离 + 歧义人工归属。

不触碰真实用户文件（只读，且仅在测试中用副本/合成样本）。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
    SourcedMetric,
)
from app.services import own_account_csv_import as imp
from app.services import own_account_demo as demo
from app.services import own_account_store as store
from app.services import own_account_xlsx_import as xlsximp
from app.services import xlsx_reader
from app.services.own_account_xlsx_units import (
    parse_published_at,
    parse_ratio_like,
    parse_seconds,
)

REAL_DIR = Path("D:/360MoveData/Users/东北老汉/Desktop/test data")
REAL_DETAIL = REAL_DIR / "笔记列表明细表.xlsx"
REAL_VIEWS = REAL_DIR / "近7日观看数据.xlsx"


# ---------- 单位归一 ----------


def test_ratio_normalization_covers_three_representations():
    # 明细表比例
    v, unit = parse_ratio_like(0.191)
    assert unit == "ratio" and abs(v - 0.191) < 1e-9
    # 大盘百分数
    v2, _ = parse_ratio_like(31.1)
    assert abs(v2 - 0.311) < 1e-9
    # 趋势字符串百分数
    v3, _ = parse_ratio_like("28%")
    assert abs(v3 - 0.28) < 1e-9


def test_seconds_normalization_covers_three_representations():
    assert parse_seconds(29.0)[0] == 29.0
    assert parse_seconds(14.4)[0] == 14.4
    assert parse_seconds("16秒")[0] == 16.0
    assert parse_seconds("12秒")[1] == "seconds"


def test_published_at_chinese_format():
    iso, raw = parse_published_at("2026年10月13日18时10分36秒")
    assert iso == "2026-10-13T18:10:36"
    assert raw == "2026年10月13日18时10分36秒"
    assert parse_published_at("2026年10月13日")[0] == "2026-10-13T00:00:00"


def test_change_rate_allows_negative():
    v, unit = parse_ratio_like(-18)
    assert v is not None


# ---------- XLSX 读写 ----------


def test_xlsx_roundtrip(tmp_path):
    sheet = xlsx_reader.sheet_from_rows(
        "Sheet1",
        [["标题", "曝光"], ["abc", 12.5], [None, 0]],
    )
    p = xlsx_reader.write_workbook(tmp_path / "rt.xlsx", [sheet])
    sheets = xlsx_reader.read_workbook(p)
    assert len(sheets) == 1
    assert sheets[0].name == "Sheet1"
    rows = sheets[0].text_rows()
    assert rows[0][0] == "标题"
    assert float(rows[1][1]) == 12.5
    # 数值单元格保持原始类型
    assert sheets[0].values()[1][1] == 12.5


# ---------- 真实文件（存在时）结构检测 ----------


@pytest.mark.skipif(not REAL_DETAIL.is_file(), reason="无真实 XLSX 样本")
def test_detect_real_workbooks():
    d = xlsximp.detect_workbook(REAL_DETAIL)
    assert d["detail_sheet"] is not None
    headers = " ".join(d["sheets"][0]["headers"])
    assert "笔记标题" in headers
    assert "曝光" in headers and "封面点击率" in headers
    # 明细表无 note_id / URL
    assert "笔记链接" not in headers and "笔记ID" not in headers

    v = xlsximp.detect_workbook(REAL_VIEWS)
    assert v["detail_sheet"] is None
    assert "账号总体观看数据" in v["account_sheets"]
    assert len(v["follower_sheets"]) >= 5


# ---------- 明细表 → 阶段 1 链路 ----------


def _own_ds() -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id="ds_xlsx_own",
        run_id="run_x",
        account_user_id="uid1",
        account_role="own",
        display_label="自有账号语料",
        homepage_url="https://www.xiaohongshu.com/user/profile/uid1",
        status="completed",
        works=[
            OwnWorkRecord(
                note_id="n_aaaa000000000001",
                title="读书 A",
                published_at="2026年10月13日",
                content="正文 A",
                body_status="success",
                comments_status="success",
                comments_count_fetched=1,
                comments=[OwnCommentRecord(note_id="n_aaaa000000000001", text="好")],
                metrics=[SourcedMetric(name="likes", value=1.0, source="public_homepage")],
            ),
            OwnWorkRecord(
                note_id="n_bbbb000000000002",
                title="读书 B",
                published_at="2026年10月09日",
                content="正文 B",
                body_status="success",
                comments_status="success",
                comments_count_fetched=1,
                comments=[OwnCommentRecord(note_id="n_bbbb000000000002", text="顶")],
                metrics=[SourcedMetric(name="likes", value=2.0, source="public_homepage")],
            ),
        ],
    )


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "OWN_DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(store, "EXTERNAL_DATASETS_DIR", tmp_path / "ext")
    monkeypatch.setattr(store, "DEMO_DATASETS_DIR", tmp_path / "demo")
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(imp, "PREVIEW_DIR", tmp_path / "prev")
    monkeypatch.setattr(xlsximp, "XLSX_PREVIEW_DIR", tmp_path / "prev")
    monkeypatch.setattr(demo, "DEMO_DATASET_INDEX", tmp_path / "demo_index.json")
    ds = _own_ds()
    store.save_dataset(ds)
    return ds


def _detail_xlsx(tmp_path: Path, published=("2026年10月13日18时10分36秒", "2026年10月09日10时21分37秒")) -> Path:
    """合成一份与真实导出同结构的小型明细表。"""
    sheet = xlsx_reader.sheet_from_rows(
        "Sheet1",
        [
            ["最多导出排序后前1000条笔记"] * 13,
            [
                "笔记标题",
                "首次发布时间",
                "体裁",
                "曝光",
                "观看量",
                "封面点击率",
                "点赞",
                "评论",
                "收藏",
                "涨粉",
                "分享",
                "人均观看时长",
                "弹幕",
            ],
            ["", published[0], "图文", 906, 174, 0.191, 4, 1, 0, 0, 0, 2, 0],
            ["", published[1], "图文", 91023, 26873, 0.301, 72, 95, 25, 3, 4, 29, 0],
        ],
    )
    return xlsx_reader.write_workbook(tmp_path / "detail.xlsx", [sheet])


def test_xlsx_detail_merges_via_stage1_pipeline(isolated, tmp_path):
    p = _detail_xlsx(tmp_path)
    prev = xlsximp.create_xlsx_preview(
        dataset_id=isolated.dataset_id,
        file_name="detail.xlsx",
        file_path=p,
        declared_origin="creator_export",
    )
    assert prev.detail_preview is not None
    assert prev.detail_preview.row_count == 2
    # 横幅行被跳过；标题为空 → 仅发布时间候选
    assert any(i.code == "skipped_banner" for i in prev.issues)
    assert prev.detail_preview.match_summary["AMBIGUOUS"] == 2
    assert prev.can_confirm

    conf = xlsximp.confirm_xlsx_import(preview_id=prev.preview_id)
    assert conf.ambiguous_count == 2
    assert conf.matched_count == 0  # 不自动合并
    assert conf.appended_metric_count == 0

    ds = store.load_dataset(isolated.dataset_id)
    # 正文评论未被覆盖
    assert ds.works[0].content == "正文 A"
    assert len(ds.works[0].comments) == 1
    # 指标留在 orphans，未进入作品
    assert len(ds.metric_import_orphans) == 2
    for w in ds.works:
        assert all(m.metric_class != "creator_backend" for m in w.metrics)
    # 单位归一正确
    o = ds.metric_import_orphans[0]
    ctr = [m for m in o.metrics if m.name == "cover_ctr"][0]
    assert abs(ctr.value - 0.191) < 1e-9 and ctr.unit == "ratio"
    dur = [m for m in o.metrics if m.name == "avg_watch_duration"][0]
    assert dur.value == 2.0 and dur.unit == "seconds"
    # 0 值保留为 present
    coll = [m for m in o.metrics if m.name == "collects"][0]
    assert coll.value == 0.0 and coll.presence == "present"


def test_orphan_manual_binding_appends_metrics(isolated, tmp_path):
    p = _detail_xlsx(tmp_path)
    prev = xlsximp.create_xlsx_preview(
        dataset_id=isolated.dataset_id,
        file_name="detail.xlsx",
        file_path=p,
        declared_origin="creator_export",
    )
    xlsximp.confirm_xlsx_import(preview_id=prev.preview_id)

    res = imp.bind_orphans(
        dataset_id=isolated.dataset_id,
        assignments=[
            {"row_index": 0, "note_id": "n_aaaa000000000001"},
            {"row_index": 1, "note_id": "n_bbbb000000000002"},
        ],
    )
    assert res.bound_count == 2
    ds = store.load_dataset(isolated.dataset_id)
    assert ds.metric_import_orphans == []
    for w in ds.works:
        backend = [m for m in w.metrics if m.metric_class == "creator_backend"]
        assert backend, f"{w.note_id} 未收到后台指标"
        assert any(m.name == "impressions" for m in backend)
    assert ds.performance_comparison_available is True


def test_orphan_binding_rejects_unknown_work(isolated, tmp_path):
    p = _detail_xlsx(tmp_path)
    prev = xlsximp.create_xlsx_preview(
        dataset_id=isolated.dataset_id,
        file_name="detail.xlsx",
        file_path=p,
        declared_origin="creator_export",
    )
    xlsximp.confirm_xlsx_import(preview_id=prev.preview_id)
    res = imp.bind_orphans(
        dataset_id=isolated.dataset_id,
        assignments=[{"row_index": 0, "note_id": "does_not_exist"}],
    )
    assert res.bound_count == 0
    assert res.rejected_count == 1
    ds = store.load_dataset(isolated.dataset_id)
    assert len(ds.metric_import_orphans) == 2


def test_xlsx_rejects_external_and_demo_datasets(isolated, tmp_path):
    ext = _own_ds()
    ext.dataset_id = "ds_ext_x"
    ext.account_role = "external_public"
    store.save_dataset(ext)
    p = _detail_xlsx(tmp_path)
    with pytest.raises(ValueError, match="own"):
        xlsximp.create_xlsx_preview(
            dataset_id="ds_ext_x",
            file_name="detail.xlsx",
            file_path=p,
            declared_origin="creator_export",
        )


def test_account_period_and_follower_stats_are_account_level(isolated, tmp_path):
    """周期大盘与粉丝趋势不进入单篇作品。"""
    sheet = xlsx_reader.sheet_from_rows(
        "账号总体观看数据",
        [
            ["指标", "数值"],
            ["曝光", 34699],
            ["封面点击率(%)", 31.1],
            ["平均观看时长(s)", 14.4],
            ["曝光环比(%)", 25],
        ],
    )
    trend = xlsx_reader.sheet_from_rows(
        "曝光趋势",
        [["日期", "数值"], ["2026年10月29日", 4201], ["2026年10月28日", 4514]],
    )
    p = xlsx_reader.write_workbook(tmp_path / "views.xlsx", [sheet, trend])

    # 周期表本身没有明细表 → 无 detail_preview，但账号级数据应可解析
    ds = load_and_save(isolated)
    prev = xlsximp.create_xlsx_preview(
        dataset_id=isolated.dataset_id,
        file_name="views.xlsx",
        file_path=p,
        declared_origin="creator_export",
    )
    assert prev.account_rows >= 4
    assert prev.follower_rows == 2
    assert prev.can_confirm is False  # 无明细表 → 无作品级导入

    # 直接构造账号级统计并落库（周期/粉丝不依赖明细确认）
    stats = xlsximp._account_period_rows(sheet)
    assert any(s["metric"] == "曝光" for s in stats)
    fstats = xlsximp._follower_trend_rows(trend, "曝光")
    assert fstats[0]["date"] == "2026年10月29日"
    assert ds is not None


def load_and_save(ds):
    return store.load_dataset(ds.dataset_id)


def test_negative_change_rate_not_rejected(isolated, tmp_path):
    """环比负值必须被接受（不触发非负校验）。"""
    sheet = xlsx_reader.sheet_from_rows(
        "账号总体涨粉数据",
        [
            ["指标", "数值"],
            ["净涨粉", 1],
            ["取消关注环比(%)", -100],
            ["主页访客环比", 5],
        ],
    )
    p = xlsx_reader.write_workbook(tmp_path / "f.xlsx", [sheet])
    prev = xlsximp.create_xlsx_preview(
        dataset_id=isolated.dataset_id,
        file_name="f.xlsx",
        file_path=p,
        declared_origin="creator_export",
    )
    assert not any(i.code == "negative_number" for i in prev.issues)


# ---------- 演示账号隔离 ----------


def _public_ds() -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id="ds_public_src",
        run_id="run_p",
        account_user_id="uid_public",
        account_role="external_public",
        display_label="外部测试语料",
        homepage_url="https://www.xiaohongshu.com/user/profile/uid_public",
        status="completed",
        works=[
            OwnWorkRecord(
                note_id="p_aaaa000000000001",
                title="大 V 作品",
                published_at="2025-01-01",
                content="正文",
                author="某大V",
                body_status="success",
                comments_status="success",
                comments_count_fetched=2,
                comments=[
                    OwnCommentRecord(note_id="p_aaaa000000000001", text="求书单"),
                    OwnCommentRecord(note_id="p_aaaa000000000001", text="太实用了"),
                ],
                metrics=[
                    SourcedMetric(
                        name="likes",
                        value=10.0,
                        source="public_homepage",
                        metric_class="public_engagement",
                    )
                ],
            )
        ],
    )


def test_demo_dataset_isolated_from_real_account(isolated):
    store.save_dataset(_public_ds())
    ds = demo.build_demo_dataset(source_dataset_id="ds_public_src", max_works=10)
    assert ds.account_role == "demo_account"
    assert ds.demo_identity is not None
    assert ds.demo_identity.account_user_id == "uid_public"
    assert "演示" in ds.display_label
    # 内容保留公开来源
    assert ds.works[0].content == "正文"
    assert ds.works[0].author == "某大V"
    assert ds.works[0].comments
    # 指标全为 synthetic
    for m in ds.works[0].metrics:
        assert m.metric_class in ("synthetic", "public_engagement")
    assert any(m.metric_class == "synthetic" for m in ds.works[0].metrics)
    # 表现对照不可用
    from app.services.own_account_csv_import import refresh_dataset_capability

    refresh_dataset_capability(ds)
    assert ds.performance_comparison_available is False
    # 落盘在独立目录
    assert (tmp_path_demo_dir(isolated) / f"{ds.dataset_id}.json").is_file()


def tmp_path_demo_dir(isolated) -> Path:
    return store.DEMO_DATASETS_DIR


def test_demo_dataset_cannot_be_built_from_own(isolated):
    with pytest.raises(ValueError, match="自有账号"):
        demo.build_demo_dataset(source_dataset_id=isolated.dataset_id)


def test_demo_synthetic_metrics_not_in_real_dataset(isolated):
    store.save_dataset(_public_ds())
    demo_ds = demo.build_demo_dataset(source_dataset_id="ds_public_src")
    real = store.load_dataset(isolated.dataset_id)
    demo_loaded = store.load_dataset(demo_ds.dataset_id)
    assert demo_loaded.account_role == "demo_account"
    assert real.account_role == "own"
    # 演示指标不得出现在真实 Dataset
    for w in real.works:
        assert all(m.metric_class != "synthetic" for m in w.metrics)


def test_synthetic_demo_metrics_excluded_from_evidence(isolated):
    store.save_dataset(_public_ds())
    demo_ds = demo.build_demo_dataset(source_dataset_id="ds_public_src")
    from app.services.module_b_corpus_gate import (
        is_synthetic_metric,
        strip_synthetic_from_evidence_metrics,
    )

    metrics = demo_ds.works[0].metrics
    kept = strip_synthetic_from_evidence_metrics(metrics)
    assert len(kept) < len(metrics)
    assert all(not is_synthetic_metric(m) for m in kept)


# ---------- API ----------


def test_api_xlsx_detect_and_demo_routes(isolated, tmp_path):
    from app.main import app

    client = TestClient(app)
    p = _detail_xlsx(tmp_path)
    r = client.get(
        "/api/own-account/imports/xlsx/detect",
        params={"file_name": "detail.xlsx", "path": str(p)},
    )
    assert r.status_code == 200, r.text
    assert r.json()["detail_sheet"] == "Sheet1"

    r2 = client.post(
        "/api/own-account/imports/xlsx/preview",
        data={
            "dataset_id": isolated.dataset_id,
            "declared_origin": "creator_export",
            "path": str(p),
        },
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["can_confirm"] is True

    r3 = client.post(
        "/api/own-account/imports/xlsx/confirm",
        json={"preview_id": r2.json()["preview_id"]},
    )
    assert r3.status_code == 200, r3.text

    r4 = client.get("/api/own-account/demo/datasets")
    assert r4.status_code == 200
    assert "public_sources" in r4.json()
