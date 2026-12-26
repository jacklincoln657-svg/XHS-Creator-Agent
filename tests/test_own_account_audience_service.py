"""自有账号受众报告服务层（M1 / M2 / 清理）单元测试。

覆盖要点
--------
1. 临时目录清理：**只删本次 run_id 目录**，不碰其它 run / 既有产物
2. 清理留痕：记录删除的文件数与体积
3. 清理幂等：目录不存在时也算成功
4. 恶意 run_id 被拒绝
5. 单篇分析失败不中断整批
6. 无评论的篇目标记 skipped
7. 采集失败逐篇记录，不中断整批
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.services.own_account_audience_service as svc


# ---------------------------------------------------------------- 清理


def test_cleanup_removes_only_target_run(tmp_path, monkeypatch):
    """只删本次 run 目录，其它 run 与无关文件必须保留。"""
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")

    mine = svc.tmp_dir_for("20260101_120000")
    other = svc.tmp_dir_for("20260101_130000")
    mine.mkdir(parents=True)
    other.mkdir(parents=True)
    (mine / "a.json").write_text("{}", encoding="utf-8")
    (other / "b.json").write_text("{}", encoding="utf-8")

    keep = tmp_path / "important.json"
    keep.write_text("{}", encoding="utf-8")

    res = svc.cleanup_tmp_dir("20260101_120000")

    assert res.succeeded is True
    assert res.removed_files == 1
    assert res.removed_bytes > 0
    assert not mine.exists()
    assert other.exists()  # 其它 run 未被动
    assert keep.exists()  # 无关文件未被动


def test_cleanup_idempotent_when_missing(tmp_path, monkeypatch):
    """目录不存在时也算成功（幂等）。"""
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")
    res = svc.cleanup_tmp_dir("20260101_120000")
    assert res.succeeded is True
    assert res.removed_files == 0


def test_cleanup_rejects_malicious_run_id(tmp_path, monkeypatch):
    """run_id 格式异常必须拒绝删除。"""
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")
    (tmp_path / "audience_tmp").mkdir(parents=True)
    victim = tmp_path / "audience_tmp" / "important"
    victim.mkdir()
    (victim / "x.json").write_text("{}", encoding="utf-8")

    res = svc.cleanup_tmp_dir("../important")
    assert res.succeeded is False
    assert "拒绝" in res.error
    assert victim.exists()  # 未被删除


def test_cleanup_counts_files_recursively(tmp_path, monkeypatch):
    """递归统计删除的文件数与体积。"""
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")
    d = svc.tmp_dir_for("20260101_120000")
    (d / "sub").mkdir(parents=True)
    (d / "a.json").write_text("x" * 100, encoding="utf-8")
    (d / "sub" / "b.json").write_text("y" * 50, encoding="utf-8")

    res = svc.cleanup_tmp_dir("20260101_120000")
    assert res.removed_files == 2
    assert res.removed_bytes == 150


def test_cleanup_result_serializable(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")
    res = svc.cleanup_tmp_dir("20260101_120000")
    payload = res.to_dict()
    assert payload["attempted"] is True
    assert "removed_kb" in payload
    assert payload["removed_kb"] == 0


# ---------------------------------------------------------------- 单篇分析


def test_analyze_single_note_success(monkeypatch):
    """成功路径：返回 snapshot dict。"""
    snap = {
        "discussion_topic": "讨论焦点",
        "consensus": "基本共识",
        "controversy": "无有效信息",
        "audience_dislikes": "无有效信息",
        "core_viewpoints": ["观点一"],
        "sentiment_trend": "友好探讨",
        "golden_quotes": [],
    }

    def fake_analyze(comments, *, note_title="", max_comments=50):
        fake_analyze.seen = (list(comments), note_title, max_comments)
        return type("S", (), {"model_dump": lambda self, mode="json": snap})()

    import app.services.comment.comment_analyzer as ca

    monkeypatch.setattr(ca, "analyze_comments", fake_analyze)

    out, err = svc.analyze_single_note(["评论A", "评论B"], note_title="标题")
    assert err == ""
    assert out["discussion_topic"] == "讨论焦点"
    assert fake_analyze.seen[1] == "标题"


def test_analyze_single_note_failure_returns_error(monkeypatch):
    """LLM 异常 → 返回 (None, error)，不抛异常。"""
    import app.services.comment.comment_analyzer as ca

    def boom(comments, *, note_title="", max_comments=50):
        raise RuntimeError("llm down")

    monkeypatch.setattr(ca, "analyze_comments", boom)

    out, err = svc.analyze_single_note(["评论A"])
    assert out is None
    assert "RuntimeError" in err


def test_analyze_single_note_empty_comments():
    out, err = svc.analyze_single_note([])
    assert out is None
    assert err == "无评论"


# ---------------------------------------------------------------- 批量分析


def _write_payload(path: Path, note_id: str, comments, title="标题"):
    path.write_text(
        json.dumps(
            {
                "note_id": note_id,
                "title": title,
                "comments_raw": comments,
                "comment_snapshot": None,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_analyze_collected_single_failure_does_not_break_batch(tmp_path, monkeypatch):
    """单篇失败不中断整批，其余篇目仍产出结果。"""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    _write_payload(tmp / "n1.json", "n1", ["评论A"])
    _write_payload(tmp / "n2.json", "n2", ["评论B"])

    import app.services.comment.comment_analyzer as ca

    def selective(comments, *, note_title="", max_comments=50):
        if "评论B" in comments[0]:
            raise RuntimeError("boom")
        return type(
            "S", (), {"model_dump": lambda self, mode="json": {"discussion_topic": "ok"}}
        )()

    monkeypatch.setattr(ca, "analyze_comments", selective)

    import asyncio

    results = asyncio.run(svc.analyze_collected(tmp))

    assert results["n1"].status == "present"
    assert results["n2"].status == "failed"
    assert "boom" in results["n2"].error


def test_analyze_collected_skips_works_without_comments(tmp_path, monkeypatch):
    """无评论的篇目标记 skipped，不调用 LLM。"""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    _write_payload(tmp / "n1.json", "n1", [])

    import asyncio

    results = asyncio.run(svc.analyze_collected(tmp))
    assert results["n1"].status == "skipped"
    assert results["n1"].comments_used == 0


def test_analyze_collected_writes_snapshot_back(tmp_path, monkeypatch):
    """分析结果写回临时目录文件。"""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    _write_payload(tmp / "n1.json", "n1", ["评论A"])

    import app.services.comment.comment_analyzer as ca

    monkeypatch.setattr(
        ca,
        "analyze_comments",
        lambda c, *, note_title="", max_comments=50: type(
            "S", (), {"model_dump": lambda self, mode="json": {"discussion_topic": "话题"}}
        )(),
    )

    import asyncio

    asyncio.run(svc.analyze_collected(tmp))

    payload = json.loads((tmp / "n1.json").read_text(encoding="utf-8"))
    assert payload["comment_snapshot"]["discussion_topic"] == "话题"
    assert payload["analyzed_at"]


def test_analyze_collected_empty_dir(tmp_path):
    import asyncio

    assert asyncio.run(svc.analyze_collected(tmp_path / "nope")) == {}


# ---------------------------------------------------------------- 采集


class _FakeClient:
    def __init__(self, results):
        self.results = results
        self.calls = []

    async def fetch_comments(self, url, *, limit=20):
        self.calls.append((url, limit))
        return self.results.get(url, {"success": False, "error": "no rule"})

    async def aclose(self):
        pass


class _Work:
    def __init__(self, note_id, url, title="标题"):
        self.note_id = note_id
        self.public_url = url
        self.title = title
        self.author = "谈亦默"


class _Dataset:
    def __init__(self, works):
        self.dataset_id = "ds_test"
        self.account_role = "external_public"
        self.account_user_id = "acct"
        self.display_label = "测试"
        self.homepage_url = "u"
        self.works = works
        self.known_limits = []


def test_collect_writes_payload_and_counts(tmp_path, monkeypatch):
    """采集成功 → 写临时文件 + 计数正确。"""
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")
    url = "https://x.com/n/1"
    client = _FakeClient(
        {url: {"success": True, "comments": [{"text": "评论A"}, {"content": "评论B"}]}}
    )

    import asyncio

    out = asyncio.run(
        svc.collect_comments(
            _Dataset([_Work("n1", url)]), run_id="20260101_120000", client=client
        )
    )

    assert out.works_collected == 1
    assert out.comments_collected == 2

    payload = json.loads(
        (tmp_path / "audience_tmp" / "20260101_120000" / "n1.json").read_text(
            encoding="utf-8"
        )
    )
    assert payload["comments_raw"] == ["评论A", "评论B"]
    assert payload["comment_snapshot"] is None


def test_collect_failure_records_error_and_continues(tmp_path, monkeypatch):
    """单篇采集失败 → 记录错误，继续下一篇。"""
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")
    good = "https://x.com/n/2"
    client = _FakeClient(
        {good: {"success": True, "comments": [{"text": "好评论"}]}}
    )

    import asyncio

    out = asyncio.run(
        svc.collect_comments(
            _Dataset([_Work("n1", "https://x.com/n/1"), _Work("n2", good)]),
            run_id="20260101_120000",
            client=client,
        )
    )

    assert out.works_failed == 1
    assert out.works_collected == 1
    assert out.errors and "n1" in out.errors[0]


def test_collect_skips_work_without_url(tmp_path, monkeypatch):
    """缺 url 的篇目跳过并计数。"""
    monkeypatch.setattr(svc, "TMP_ROOT", tmp_path / "audience_tmp")
    client = _FakeClient({})

    import asyncio

    out = asyncio.run(
        svc.collect_comments(
            _Dataset([_Work("n1", "")]), run_id="20260101_120000", client=client
        )
    )
    assert out.works_failed == 1
    assert "缺少" in out.errors[0]


# ---------------------------------------------------------------- 汇总接线


def test_build_digest_from_collected_attaches_snapshots():
    """采集结果 + 单篇分析 → 汇总文件带单篇观察。"""
    ds = _Dataset([_Work("n1", "u1"), _Work("n2", "u2")])
    analyses = {
        "n1": svc.SingleAnalysis(
            note_id="n1", status="present", snapshot={"discussion_topic": "话题一"}
        ),
        "n2": svc.SingleAnalysis(note_id="n2", status="failed", error="x"),
    }
    d = svc.build_digest_from_collected(ds, analyses)
    assert d.works_with_snapshot == 1
    assert d.works[0].snapshot["discussion_topic"] == "话题一"
    assert d.works[1].snapshot_status == "failed"
    assert "本篇单篇分析失败" in d.to_markdown()
