"""导入期跨作品门槛提示（`corpus_gate_hint`）。

**为什么需要**：`evaluate_corpus_gate` 的门槛提示原本只在**分析完成后**的
`corpus_gate` 字段里返回（前端 `module_b_analysis.html` 的 `gateBox` 展示）。
用户在**导入那一刻**看不到"作品数够不够跨作品分析"，要等跑完分析才知道。

本测试固化：导入预览也返回同一套门槛判定（**复用既有唯一判定源**，
不新建第二套门槛逻辑）。

⚠️ 只覆盖本次改动相关的行为，不跑全量。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
)
from app.services import own_account_csv_import as imp
from app.services import own_account_store as store
from app.services.module_b_corpus_gate import evaluate_corpus_gate

# 三篇**主题互不相同**的正文（去重按 Jaccard 相似度 0.82 折叠同题改写；
# 三篇若高度相似会被判为"独立方向不足 2 个"⇒ 无法验证 ready 分支）
_DISTINCT_BODY = [
    "本篇讨论历史断代与朝代脉络，梳理宋史与明史之间的制度演变。",
    "本篇讨论译本选择与翻译质量，比较不同译本在语感上的差别。",
    "本篇讨论童书适读年龄分层，说明低龄读者的认知特点与选书原则。",
]


def _ds_with_works(dataset_id: str, *, work_count: int, comment_works: int) -> AccountPerformanceDataset:
    """构造一个 own Dataset：正文全部可读，其中 `comment_works` 篇带已核验评论。"""
    works = []
    for i in range(work_count):
        comments = []
        if i < comment_works:
            comments.append(
                OwnCommentRecord(
                    note_id=f"6ace039c0000000015009e{i:02d}",
                    comment_id=f"c{i}",
                    text=f"评论内容 {i}",
                    attribution_ok=True,
                    source="opencli_comments",
                )
            )
        works.append(
            OwnWorkRecord(
                note_id=f"6ace039c0000000015009e{i:02d}",
                title=f"作品 {i}",
                content=(
                    f"这是第 {i} 篇作品的正文，内容长度足够通过可读判定。"
                    + _DISTINCT_BODY[i]
                ),
                body_status="success",
                comments_status="success",
                comments=comments,
            )
        )
    return AccountPerformanceDataset(
        dataset_id=dataset_id,
        run_id="run_test",
        account_user_id="69115cd90000000037030b60",
        account_role="own",
        display_label="自有账号语料",
        homepage_url="https://www.xiaohongshu.com/user/profile/69115cd90000000037030b60",
        status="completed",
        created_at="2026-10-29T00:00:00+00:00",
        updated_at="2026-10-29T00:00:00+00:00",
        works=works,
    )


def _rows():
    return [
        {"note_id": "6ace039c0000000015009e00", "metric": "曝光", "value": "100"},
        {"note_id": "6ace039c0000000015009e01", "metric": "曝光", "value": "200"},
    ]


def _preview(dataset_id: str):
    return imp.create_preview_from_rows(
        dataset_id=dataset_id,
        file_name="t.csv",
        headers=["note_id", "metric", "value"],
        rows=_rows(),
        declared_origin="synthetic",
    )


@pytest.fixture()
def thin_ds(tmp_path, monkeypatch):
    """3 篇正文可读，但只有 2 篇带评论 ⇒ 应判 thin_data（评论作品不足 3 篇）。"""
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path / "datasets")
    (tmp_path / "datasets").mkdir(parents=True, exist_ok=True)
    ds = _ds_with_works("ds_hint_thin", work_count=3, comment_works=2)
    store.save_dataset(ds)
    return ds


@pytest.fixture()
def ready_ds(tmp_path, monkeypatch):
    """3 篇正文 + 3 篇评论 ⇒ 应判 ready。"""
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path / "datasets")
    (tmp_path / "datasets").mkdir(parents=True, exist_ok=True)
    ds = _ds_with_works("ds_hint_ready", work_count=3, comment_works=3)
    store.save_dataset(ds)
    return ds


# ── 1. 字段存在且被填充 ──────────────────────────────────────────────


def test_preview_result_has_corpus_gate_hint_field():
    assert "corpus_gate_hint" in imp.ImportPreviewResult.model_fields


def test_preview_returns_corpus_gate_hint(thin_ds):
    p = _preview("ds_hint_thin")
    hint = p.corpus_gate_hint
    assert hint, "corpus_gate_hint 不应为空"
    assert "capability" in hint
    assert hint["min_body_works"] == 3
    assert hint["min_comment_works"] == 3


# ── 2. 与既有门禁判定一致（单一真相源）──────────────────────────────


def test_hint_matches_evaluate_corpus_gate(thin_ds):
    """导入期提示必须与 `evaluate_corpus_gate` 完全一致 ⇒ 不新建第二套判定。"""
    p = _preview("ds_hint_thin")
    gate = evaluate_corpus_gate(thin_ds)
    hint = p.corpus_gate_hint
    assert hint["capability"] == gate.capability
    assert hint["passed_for_cross_work"] == gate.passed_for_cross_work
    assert hint["body_readable"] == gate.body_readable
    assert hint["comments_attributed"] == gate.comments_attributed
    assert list(hint["reasons"]) == list(gate.reasons or [])


def test_hint_reports_blocked_reason(thin_ds):
    """样本不足时必须给出**可执行**的缺项原因（含门槛数字）。"""
    hint = _preview("ds_hint_thin").corpus_gate_hint
    assert hint["capability"] in ("thin_data", "blocked")
    if hint["capability"] == "blocked":
        assert hint["reasons"], "blocked 时必须说明缺什么"
        assert any("≥3" in r for r in hint["reasons"]), "原因必须含门槛数字"


def test_hint_ready_when_enough_corpus(ready_ds):
    hint = _preview("ds_hint_ready").corpus_gate_hint
    assert hint["capability"] == "ready"
    assert hint["passed_for_cross_work"] is True
    assert hint["reasons"] == []


# ── 3. 判定失败不得阻断导入 ──────────────────────────────────────────


def test_hint_failure_does_not_block_import(thin_ds, monkeypatch):
    """门禁判定抛异常时，导入仍须成功（提示降级为 error 字段）。"""

    def _boom(*_a, **_k):
        raise RuntimeError("模拟门禁异常")

    monkeypatch.setattr(
        "app.services.module_b_corpus_gate.evaluate_corpus_gate", _boom, raising=True
    )
    p = _preview("ds_hint_thin")
    assert p.preview_id  # 导入未被阻断
    assert p.corpus_gate_hint.get("error")


# ── 4. 前端接线：预览区展示门槛提示 ──────────────────────────────────


def test_frontend_shows_import_gate_hint():
    """前端必须在导入预览处渲染门槛提示（否则用户看不到）。

    导入入口已迁至「账号内容分析（个人用）」页，门槛提示随导入流程一起迁移。
    """
    html = Path("static/own_account.html").read_text(encoding="utf-8")
    assert 'id="csvGateHint"' in html
    assert "corpus_gate_hint" in html
    # 提示文案必须包含门槛数字，用户才知道要补几篇
    assert "min_body_works" in html and "min_comment_works" in html
