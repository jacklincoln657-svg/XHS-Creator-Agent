"""自有账号受众报告 API 端点测试。

覆盖
----
1. **参数校验**：既没 URL 也没 dataset_id → 422
2. **404**：dataset 不存在
3. **一步模式**：给 homepage_url → 内部建 dataset → 全链路
4. **两步模式**：给 dataset_id → 复用已有数据集
5. **清理留痕**：无论成败都清理临时目录，且结果写进响应
6. **错误处理**：LLM 失败 → 502 + 可读中文提示（不是 500 堆栈）
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.api.routes_own_account_audience as routes
from app.services.own_account_audience_service import (
    CleanupResult,
    CollectOutcome,
    SingleAnalysis,
)


# ---------------------------------------------------------------- fixtures


class _Comment:
    def __init__(self, text, likes=0):
        self.text = text
        self.likes = likes


class _Work:
    def __init__(self, nid, title="标题", comments=None):
        self.note_id = nid
        self.title = title
        self.public_url = f"https://x.com/n/{nid}"
        self.author = "某创作者"
        self.comments = comments if comments is not None else [_Comment("读者评论A")]


class _Dataset:
    def __init__(self, works):
        self.dataset_id = "ds_new"
        self.account_role = "external_public"
        self.account_user_id = "acct"
        self.display_label = "外部测试语料"
        self.homepage_url = "https://x.com/p/1"
        self.works = works
        self.known_limits = ["外部语料"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    """把报告/汇总产物隔离到 tmp_path，避免测试污染真实数据目录。"""
    import app.services.own_account_audience_digest as digest_mod
    import app.services.own_account_audience_report as report_mod

    monkeypatch.setattr(report_mod, "REPORT_DIR", tmp_path / "report")
    monkeypatch.setattr(digest_mod, "DIGEST_DIR", tmp_path / "digest")

    from app.main import app

    return TestClient(app)


def _patch_pipeline(monkeypatch, *, collect_ok=True, llm_error=None):
    """把采集 / 分析两段替换成可控的假实现。"""
    monkeypatch.setattr(routes, "stage_comments_from_dataset", _fake_stage(collect_ok))
    monkeypatch.setattr(routes, "collect_comments", _fake_collect(collect_ok))
    monkeypatch.setattr(routes, "analyze_collected", _fake_analyze())
    monkeypatch.setattr(routes, "cleanup_tmp_dir", _fake_cleanup())
    monkeypatch.setattr(routes, "_ensure_dataset", _fake_ensure())
    monkeypatch.setattr(routes, "load_dataset", _fake_load_dataset())
    if llm_error:
        monkeypatch.setattr(routes, "analyze_audience", _raise(llm_error))
    else:
        monkeypatch.setattr(routes, "analyze_audience", _fake_analyze_audience())


def _fake_load_dataset():
    def _f(dataset_id):
        if dataset_id == "ds_nope":
            return None
        return _Dataset([_Work("n1")])

    return _f


def _fake_stage(ok=True):
    async def _f(ds, *, run_id=None, max_works=None):
        out = CollectOutcome(
            run_id=run_id or "r", dataset_id="ds_new", tmp_dir="/tmp/x"
        )
        out.works_total = 1
        if ok:
            out.works_collected = 1
            out.comments_collected = 1
        else:
            out.works_failed = 1
            out.errors.append("n1: 采集失败")
        return out

    return _f


def _fake_collect(ok=True):
    async def _f(ds, *, run_id=None, comment_limit=80, max_works=None):
        return await _fake_stage(ok)(ds, run_id=run_id, max_works=max_works)

    return _f


def _fake_analyze():
    async def _f(tmp_dir, *, dataset=None, concurrency=4, max_comments=50):
        return {
            "n1": SingleAnalysis(
                note_id="n1",
                status="present",
                snapshot={"discussion_topic": "话题"},
                comments_used=1,
            )
        }

    return _f


def _fake_cleanup():
    def _f(run_id):
        return CleanupResult(
            attempted=True,
            succeeded=True,
            removed_files=2,
            removed_bytes=1024,
            tmp_dir=f"tmp/{run_id}",
        )

    return _f


def _fake_ensure():
    async def _f(req):
        return _Dataset([_Work("n1")]), "ds_new"

    return _f


def _fake_analyze_audience():
    def _f(digest, **kw):
        from app.models.own_account_audience import AudienceReport

        return AudienceReport(
            overall_summary="总结",
            content_feedback="反馈",
            creation_insights=[],
            dataset_id="ds_new",
            account_label="某创作者",
            analysis_scope={"reader_comments": 1},
        )

    return _f


def _raise(msg):
    def _f(digest, **kw):
        raise routes.AudienceAnalysisError(msg)

    return _f


# ---------------------------------------------------------------- 测试


def test_run_requires_url_or_dataset_id(client, monkeypatch):
    """两个入口都没给 → 422。"""
    r = client.post("/api/own-account/audience-report/run", json={})
    assert r.status_code == 422
    assert "homepage_url" in r.json()["detail"]


def test_run_returns_404_for_unknown_dataset(client, monkeypatch):
    """dataset 不存在 → 404。"""
    r = client.post(
        "/api/own-account/audience-report/run", json={"dataset_id": "ds_nope"}
    )
    assert r.status_code == 404


def test_run_one_step_mode_with_homepage_url(client, monkeypatch):
    """一步模式：只给 homepage_url 就跑完全链路。"""
    _patch_pipeline(monkeypatch)

    r = client.post(
        "/api/own-account/audience-report/run",
        json={
            "homepage_url": "https://www.xiaohongshu.com/user/profile/abc",
            "account_role": "external_public",
        },
    )
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["dataset_id"] == "ds_new"
    assert j["created_dataset_id"] == "ds_new"
    assert j["report"]["overall_summary"] == "总结"
    assert j["report_md_path"].endswith(".md")


def test_run_two_step_mode_with_dataset_id(client, monkeypatch):
    """两步模式：给 dataset_id 复用已有数据集。"""
    _patch_pipeline(monkeypatch)

    r = client.post(
        "/api/own-account/audience-report/run", json={"dataset_id": "ds_existing"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["dataset_id"] == "ds_existing"


def test_run_includes_cleanup_record(client, monkeypatch):
    """清理结果要写进响应（留痕）。"""
    _patch_pipeline(monkeypatch)

    r = client.post(
        "/api/own-account/audience-report/run", json={"dataset_id": "ds_existing"}
    )
    assert r.status_code == 200
    cl = r.json()["cleanup"]
    assert cl["succeeded"] is True
    assert cl["removed_files"] == 2


def test_run_llm_failure_returns_502_not_500(client, monkeypatch):
    """LLM 失败 → 502 + 可读提示，不抛 500 堆栈。"""
    _patch_pipeline(monkeypatch, llm_error="LLM 服务余额不足（402），请先充值。")

    r = client.post(
        "/api/own-account/audience-report/run", json={"dataset_id": "ds_existing"}
    )
    assert r.status_code == 502
    assert "余额不足" in r.json()["detail"]


def test_run_no_comments_returns_502(client, monkeypatch):
    """没采到评论 → 502，且说明原因。"""
    _patch_pipeline(monkeypatch, collect_ok=False)

    r = client.post(
        "/api/own-account/audience-report/run", json={"dataset_id": "ds_existing"}
    )
    assert r.status_code == 502
    assert "采集未获得任何评论" in r.json()["detail"]


def test_analyze_404_for_missing_dataset(client):
    r = client.post(
        "/api/own-account/audience-report/analyze", json={"dataset_id": "ds_nope"}
    )
    assert r.status_code == 404


def test_analyze_404_for_missing_digest(client, monkeypatch):
    """汇总文件不存在 → 404。"""
    monkeypatch.setattr(routes, "load_dataset", _fake_load_dataset())
    monkeypatch.setattr(routes, "load_digest", lambda _ds: None)
    r = client.post(
        "/api/own-account/audience-report/analyze", json={"dataset_id": "ds_x"}
    )
    assert r.status_code == 404
    assert "汇总文件不存在" in r.json()["detail"]


def test_analyze_llm_failure_returns_502(client, monkeypatch):
    """analyze 端点同样要兜住 LLM 异常。"""
    monkeypatch.setattr(routes, "load_dataset", _fake_load_dataset())
    monkeypatch.setattr(routes, "load_digest", lambda _ds: object())
    monkeypatch.setattr(routes, "analyze_audience", _raise("LLM 调用失败（Timeout）。"))
    r = client.post(
        "/api/own-account/audience-report/analyze", json={"dataset_id": "ds_x"}
    )
    assert r.status_code == 502
    assert "LLM 调用失败" in r.json()["detail"]


def test_get_report_404_when_missing(client, monkeypatch):
    monkeypatch.setattr(routes, "load_report", lambda _ds: None)
    r = client.get("/api/own-account/audience-report/ds_nope")
    assert r.status_code == 404


# ---------------------------------------------------------------- 报告列表


def test_list_reports_empty_when_no_files(client, monkeypatch, tmp_path):
    """目录为空 → 返回空列表，不报错。"""
    import app.services.own_account_audience_report as report_mod

    monkeypatch.setattr(report_mod, "REPORT_DIR", tmp_path / "empty")
    r = client.get("/api/own-account/audience-report/list")
    assert r.status_code == 200
    assert r.json()["datasets"] == []


def test_list_reports_returns_fields(client, monkeypatch, tmp_path):
    """列表要带账号名/作品数/评论数，且按生成时间倒序。"""
    import json as _json

    import app.services.own_account_audience_report as report_mod

    d = tmp_path / "reports"
    d.mkdir()
    (d / "ds_a.json").write_text(
        _json.dumps(
            {
                "account_label": "谈亦默",
                "account_role": "external_public",
                "homepage_url": "https://x/1",
                "generated_at": "2026-01-01T00:00:00",
                "analysis_scope": {
                    "works_total": 10,
                    "works_with_comments": 10,
                    "reader_comments": 420,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d / "ds_b.json").write_text(
        _json.dumps(
            {
                "account_label": "逝水",
                "account_role": "external_public",
                "generated_at": "2026-02-01T00:00:00",
                "analysis_scope": {"works_with_comments": 10, "reader_comments": 265},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(report_mod, "REPORT_DIR", d)

    r = client.get("/api/own-account/audience-report/list")
    assert r.status_code == 200
    rows = r.json()["datasets"]
    assert len(rows) == 2
    # 时间倒序 → ds_b（2026-02）在前
    assert rows[0]["dataset_id"] == "ds_b"
    assert rows[0]["account_label"] == "逝水"
    assert rows[0]["work_count"] == 10
    assert rows[0]["reader_comment_count"] == 265
    assert rows[1]["dataset_id"] == "ds_a"
    assert rows[1]["account_label"] == "谈亦默"


def test_list_reports_skips_broken_json(client, monkeypatch, tmp_path):
    """坏文件跳过，不让整个列表挂掉。"""
    import app.services.own_account_audience_report as report_mod

    d = tmp_path / "reports"
    d.mkdir()
    (d / "ds_ok.json").write_text(
        '{"account_label": "甲", "analysis_scope": {"reader_comments": 5}}',
        encoding="utf-8",
    )
    (d / "ds_bad.json").write_text("{ not json", encoding="utf-8")
    monkeypatch.setattr(report_mod, "REPORT_DIR", d)

    r = client.get("/api/own-account/audience-report/list")
    assert r.status_code == 200
    rows = r.json()["datasets"]
    assert len(rows) == 1
    assert rows[0]["dataset_id"] == "ds_ok"


def test_list_route_not_shadowed_by_dataset_id(client):
    """/list 不能被 /{dataset_id} 抢走（路由顺序）。"""
    r = client.get("/api/own-account/audience-report/list")
    assert r.status_code == 200
    assert "datasets" in r.json()


def test_run_does_not_pollute_real_report_dir(client, monkeypatch):
    """跑一次 run 之后，真实产物目录不能多出 ds_new.* 这类假文件。

    注意：client fixture 已把 REPORT_DIR 重定向到 tmp_path，
    这里要比对的是**真实目录**（硬编码路径），而不是已被重定向的常量。
    """
    real_dir = Path("data/raw/own_account/audience_report")
    before = set(real_dir.glob("ds_new.*")) if real_dir.exists() else set()

    _patch_pipeline(monkeypatch)
    r = client.post(
        "/api/own-account/audience-report/run", json={"dataset_id": "ds_existing"}
    )
    assert r.status_code == 200

    after = set(real_dir.glob("ds_new.*")) if real_dir.exists() else set()
    assert after == before, f"测试污染了真实产物目录：{after - before}"
