"""Direct（开始创作）路径的采集档位定向测试。

背景：Direct 路径此前**硬编码** `target_count=20` 且不传 `crawl_depth`
⇒ 恒定走 standard（池 90 / 墙钟 400），用户在「开始创作」页**无法选 quick**。

本文件只覆盖 A 阶段新增的档位接线，不测其它 Direct 行为。
"""

from __future__ import annotations

import pytest

from app.models.schemas import DirectTaskCreateRequest, DirectTaskRecord
from app.services.direct.task_service import _build_search_request
from app.services.direct.task_store import (
    _normalize_crawl_depth,
    create_task_record,
    load_task,
)
from app.services.research.material_limits import DEPTH_TARGET_COUNTS, depth_target_count


# ── 1. 档位归一 ───────────────────────────────────────────────────────────


def test_normalize_crawl_depth():
    assert _normalize_crawl_depth("quick") == "quick"
    assert _normalize_crawl_depth("Quick") == "quick"
    assert _normalize_crawl_depth("standard") == "standard"
    # 非法值 / 缺省 ⇒ standard（存量任务无该字段时行为不变）
    assert _normalize_crawl_depth("bogus") == "standard"
    assert _normalize_crawl_depth(None) == "standard"
    assert _normalize_crawl_depth("") == "standard"


# ── 2. 档位 → 入选条数 ───────────────────────────────────────────────────


def test_depth_target_counts():
    assert DEPTH_TARGET_COUNTS["quick"] == 12
    assert DEPTH_TARGET_COUNTS["standard"] == 20
    assert depth_target_count("quick") == 12
    assert depth_target_count("standard") == 20
    assert depth_target_count("bogus") == 20


# ── 3. task 记录落盘 ─────────────────────────────────────────────────────


def test_create_task_record_persists_depth(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.direct.task_store.TASKS_DIR", tmp_path / "direct_tasks"
    )
    rec = create_task_record(subject="职场跳槽时机", crawl_depth="quick")
    assert rec["crawl_depth"] == "quick"
    # 落盘后重新读回仍是 quick
    assert load_task(rec["task_id"])["crawl_depth"] == "quick"


def test_create_task_record_defaults_to_standard(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.direct.task_store.TASKS_DIR", tmp_path / "direct_tasks"
    )
    rec = create_task_record(subject="职场跳槽时机")
    assert rec["crawl_depth"] == "standard"


def test_legacy_task_without_depth_reads_as_standard(tmp_path, monkeypatch):
    """存量 task 没有 crawl_depth 字段 ⇒ 读取时按 standard（无需数据迁移）。"""
    monkeypatch.setattr(
        "app.services.direct.task_store.TASKS_DIR", tmp_path / "direct_tasks"
    )
    rec = create_task_record(subject="职场跳槽时机")
    rec.pop("crawl_depth", None)
    from app.services.direct.task_store import save_task

    save_task(rec)
    loaded = load_task(rec["task_id"])
    assert "crawl_depth" not in loaded
    assert _normalize_crawl_depth(loaded.get("crawl_depth")) == "standard"


# ── 4. SearchCrawlRequest 构造（决定实际跑哪档）──────────────────────────


def _req_for(depth: str):
    rec = {"subject": "职场跳槽时机", "user_goal": "共鸣向", "crawl_depth": depth}
    return _build_search_request(rec)


def test_build_search_request_uses_task_depth():
    quick = _req_for("quick")
    assert quick.crawl_depth == "quick"
    assert quick.target_count == 12

    standard = _req_for("standard")
    assert standard.crawl_depth == "standard"
    assert standard.target_count == 20


def test_build_search_request_legacy_task_defaults_standard():
    """存量 task（无 crawl_depth）⇒ standard，行为与改动前完全一致。"""
    req = _build_search_request({"subject": "职场跳槽时机", "user_goal": "共鸣向"})
    assert req.crawl_depth == "standard"
    assert req.target_count == 20


# ── 5. API schema ─────────────────────────────────────────────────────────


def test_direct_task_create_request_depth_default():
    assert DirectTaskCreateRequest(subject="x").crawl_depth == "standard"
    assert DirectTaskCreateRequest(subject="x", crawl_depth="quick").crawl_depth == "quick"


def test_direct_task_record_carries_depth():
    assert DirectTaskRecord(task_id="dt_x", stage="idle").crawl_depth == "standard"
