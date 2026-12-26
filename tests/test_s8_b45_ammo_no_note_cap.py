# -*- coding: utf-8 -*-
"""S8 批次 4.5 · 修复一：Writer 素材接收 —— 取消篇数截断 + 评论分析解耦。

## 背景

`MAX_NOTES = 3` 是 `prompt_block` 时代的遗留值（原始目的是省评论分析调用，
**不是**限制素材量）。改用分块预算时只改了字符预算、没改篇数上限 ⇒ 遗留至今。

**后果**：用户在材料面板勾选 N 篇 →
- `analyze_notes`：N 篇全进（筛选在「标题与选题」层**真实有效**）
- `build_writing_ammo`：**只取 3 篇** ⇒ 正文素材层**筛选意图完全丢失**
- 且因 `creation_goal` 为空导致排序退化，这 3 篇**不可控**

**架构原则**（本次修复确立）：
> 上游筛选负责控制成本；**下游接收负责完整性**；
> 素材处理负责信息组织（字符预算 + 优先级 + 去重）。
> 字符预算可限制**表达长度**，但**不得反过来限制接收数量**。

## 本文件覆盖的验收项（对应 plan §八）

- 验证要求 1：两个入口都能将**全部已选笔记**送入同一套处理流程
- 验证要求 2：**包括超过 20 篇的情况**
- 验证要求 6：**评论分析超预算时，正文仍完整接收**（不丢笔记，只少评论信号），且有留痕
- 修复一·B：丢弃三类分档（数量截断 / 质量过滤 / 字符预算裁 claim）
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models.schemas import CommentAnalysisSnapshot, NoteItem
from app.services.writing_ammo import (
    AUDIENCE_INSIGHT_BUDGET,
    CONTENT_MATERIAL_BUDGET,
    MAX_NOTES,
    MAX_ON_DEMAND_ANALYZE,
    build_writing_ammo,
)


@pytest.fixture(autouse=True)
def _stub_default_body_analyze(monkeypatch):
    """隔离 `build_writing_ammo` 的默认正文分析 LLM 入口。

    `allow_body_analyze` 默认为 True，未显式传 `body_analyze_fn` 时
    `writing_ammo` 会惰性取 `analyze_bundle_body` 并发真实 LLM 请求。
    本文件验证「接收不截断 / 预算独立计数」，不是正文语义分析质量，
    故在 `body_analysis_service` 这一默认实现处 stub；显式传
    `body_analyze_fn=` 的用例（如预算耗尽仍保留正文 claim）不受影响。
    """
    from app.models.schemas import NoteBodyAnalysis

    def fake_body(bundle):
        body = str(getattr(bundle, "raw_content", "") or "")
        return NoteBodyAnalysis(
            note_id=str(getattr(bundle, "note_id", "") or ""),
            title=str(getattr(bundle, "title", "") or ""),
            body_chars=len(body),
            body_total_chars=len(body),
            notes="test stub: body analysis isolated",
        )

    monkeypatch.setattr(
        "app.services.body_analysis_service.analyze_bundle_body", fake_body
    )


def _nid(i: int) -> str:
    """造一个合法的 24 位 note id。"""
    return f"{'a' * 22}{i:02d}"


def _note(i: int, *, title: str | None = None, body: str | None = None) -> NoteItem:
    nid = _nid(i)
    return NoteItem(
        title=title or f"笔记{i}",
        content=body if body is not None else ("正文内容" * 60),
        likes=1,
        url=f"https://www.xiaohongshu.com/explore/{nid}",
    )


def _seed_bundle(
    tmp_path: Path,
    monkeypatch,
    i: int,
    *,
    with_snapshot: bool,
    with_comments: bool = True,
) -> str:
    """落盘一个 NoteBundle，返回 note_id。"""
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes"
    )
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    nid = _nid(i)
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        title=f"笔记{i}",
        raw_content=("正文内容" * 60),
        comments=[{"text": "评论", "likes": 1}] if with_comments else [],
    )
    if with_snapshot:
        write_comment_snapshot(
            nid,
            CommentAnalysisSnapshot(
                discussion_topic="话题",
                consensus="共识",
                controversy="",
                audience_dislikes="",
                core_viewpoints=[],
                sentiment_trend="",
                golden_quotes=[],
            ),
        )
    return nid


# ── 1. 取消篇数截断 ────────────────────────────────────────────────────


def test_no_note_cap_all_selected_notes_are_accepted(tmp_path, monkeypatch):
    """验证要求 1/2：全部已选笔记都进入素材包（不再截断到 3 篇）。"""
    for i in range(12):
        _seed_bundle(tmp_path, monkeypatch, i, with_snapshot=True)

    notes = [_note(i) for i in range(12)]
    pack = build_writing_ammo(
        notes,
        audience="二次元",
        goal="角色动机",
        allow_on_demand_analyze=False,
    )

    assert len(pack.notes) == 12, "篇数截断未取消"
    assert len(pack.selected_note_ids) == 12
    # 不应出现「因数量被丢弃」的痕迹
    assert not any(d.startswith("skip_cap") for d in pack.degraded)


def test_over_twenty_notes_all_accepted(tmp_path, monkeypatch):
    """验证要求 2：**超过 20 篇**（模块二用户自选场景）也全部接收。"""
    total = 25
    for i in range(total):
        _seed_bundle(tmp_path, monkeypatch, i, with_snapshot=True)

    notes = [_note(i) for i in range(total)]
    pack = build_writing_ammo(
        notes,
        audience="泛读者",
        goal="写作素材",
        allow_on_demand_analyze=False,
    )

    assert len(pack.notes) == total
    assert len(pack.selected_note_ids) == total
    assert len(pack.selected_note_ids) > 20


def test_max_notes_constant_is_retained_as_default_only():
    """`MAX_NOTES` 数值保留（向后兼容），但**不再用于截断**。"""
    assert MAX_NOTES == 3
    # 独立预算已与篇数解耦
    assert MAX_ON_DEMAND_ANALYZE != MAX_NOTES


# ── 2. 修复一·A：正文接收与评论分析彻底分离 ──────────────────────────


def test_comment_budget_exhausted_does_not_drop_body(tmp_path, monkeypatch):
    """验证要求 6：评论分析预算用尽 ⇒ **只少评论信号，不丢正文**。

    场景：2 篇笔记都有评论但无快照；预算设为 1。
    ⇒ 第 2 篇拿不到评论信号，但**正文仍必须进入素材包**。
    """
    _seed_bundle(tmp_path, monkeypatch, 1, with_snapshot=False)
    _seed_bundle(tmp_path, monkeypatch, 2, with_snapshot=False)

    calls = []

    def fake_analyze(comments, *, note_title=""):
        calls.append(note_title)
        return CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="",
            audience_dislikes="",
            core_viewpoints=[],
            sentiment_trend="",
            golden_quotes=[],
        )

    pack = build_writing_ammo(
        [_note(1), _note(2)],
        audience="泛读者",
        goal="写作",
        analyze_fn=fake_analyze,
        max_on_demand_analyze=1,
        allow_on_demand_analyze=True,
        allow_body_analyze=False,
    )

    # 补跑次数受独立预算限制
    assert len(calls) == 1
    assert pack.on_demand_analyze_count == 1

    # ⚠️ 关键：**两篇正文都在**（没因评论预算被丢弃）
    assert len(pack.notes) == 2, "评论预算用尽导致笔记被丢弃 —— 违反修复一·A"
    assert len(pack.selected_note_ids) == 2

    # 留痕：哪一篇因预算没拿到评论信号
    assert len(pack.analyze_budget_exhausted_ids) == 1
    exhausted = set(pack.analyze_budget_exhausted_ids)
    assert exhausted <= set(pack.selected_note_ids), "预算用尽列表必须仍在素材包内"
    assert any(d.startswith("analyze_budget_exhausted:") for d in pack.degraded)


def test_budget_exhausted_note_still_has_body_claims(tmp_path, monkeypatch):
    """预算用尽的那一篇，**正文 claim 仍被提取**（只是没有评论信号）。"""
    _seed_bundle(tmp_path, monkeypatch, 1, with_snapshot=False)
    _seed_bundle(tmp_path, monkeypatch, 2, with_snapshot=False)

    analyzed_bodies: list[str] = []

    def fake_body_analyze(body, *, title="", note_id="", **_kw):
        analyzed_bodies.append(note_id)
        from app.models.schemas import NoteBodyAnalysis

        return NoteBodyAnalysis(
            note_id=note_id,
            title=title,
            claims=[
                {
                    "claim_type": "content",
                    "text": "正文主张",
                    "evidence": [{"excerpt": "原文", "verified": True}],
                }
            ],
        )

    def fake_analyze(comments, *, note_title=""):
        return CommentAnalysisSnapshot(
            discussion_topic="t",
            consensus="c",
            controversy="",
            audience_dislikes="",
            core_viewpoints=[],
            sentiment_trend="",
            golden_quotes=[],
        )

    pack = build_writing_ammo(
        [_note(1), _note(2)],
        audience="泛读者",
        goal="写作",
        analyze_fn=fake_analyze,
        body_analyze_fn=fake_body_analyze,
        max_on_demand_analyze=1,
        allow_on_demand_analyze=True,
        allow_body_analyze=True,
    )

    # ⚠️ 正文分析对**两篇都跑了**（不受评论预算影响）
    assert len(analyzed_bodies) == 2, "评论预算不得影响正文分析"
    assert pack.content_material_block, "正文材料块应有内容"


def test_snapshot_reused_zero_llm_calls(tmp_path, monkeypatch):
    """有快照的笔记 ⇒ 零 LLM 调用（复用优先，成本增量接近零）。"""
    for i in (1, 2, 3):
        _seed_bundle(tmp_path, monkeypatch, i, with_snapshot=True)

    def boom(*a, **kw):
        raise AssertionError("有快照时不应触发评论分析")

    pack = build_writing_ammo(
        [_note(1), _note(2), _note(3)],
        audience="泛读者",
        goal="写作",
        analyze_fn=boom,
        allow_on_demand_analyze=True,
        allow_body_analyze=False,
    )

    assert pack.on_demand_analyze_count == 0
    assert len(pack.notes) == 3
    assert pack.analyze_budget_exhausted_ids == []


# ── 3. 修复一·B：丢弃三类分档 ──────────────────────────────────────────


def test_quality_filter_is_distinct_from_cap_drop(tmp_path, monkeypatch):
    """质量过滤（空正文无信号）⇒ 整篇排除，但**标记与数量截断不同**。

    修复一·B 要求审计报告区分三类丢弃；这里固化「质量过滤」的既有标记。
    """
    # 无 bundle、无快照、无正文 ⇒ 被质量过滤
    pack = build_writing_ammo(
        [NoteItem(title="空篇", content="", likes=1, url="")],
        audience="泛读者",
        goal="写作",
        allow_on_demand_analyze=False,
        allow_body_analyze=False,
    )
    assert pack.notes == []
    assert any(d.startswith("skip_thin:") for d in pack.degraded)
    # ⚠️ 不应出现「数量截断」的标记
    assert not any("cap" in d for d in pack.degraded)


# ── 4. 预算恒定（不随笔记数量增长） ────────────────────────────────────


def test_material_budget_does_not_grow_with_note_count(tmp_path, monkeypatch):
    """验证要求 5：**素材预算不变**，不因取消篇数上限而随笔记数量增长。"""
    for count in (3, 12, 25):
        for i in range(count):
            _seed_bundle(tmp_path, monkeypatch, i, with_snapshot=True)
        pack = build_writing_ammo(
            [_note(i) for i in range(count)],
            audience="泛读者",
            goal="写作",
            allow_on_demand_analyze=False,
            allow_body_analyze=False,
        )
        # 内容块恒定在预算内（+ 省略说明余量）
        assert len(pack.content_material_block) <= CONTENT_MATERIAL_BUDGET + 200
        assert len(pack.audience_insight_block) <= AUDIENCE_INSIGHT_BUDGET + 200
        # 全部笔记都进了素材包
        assert len(pack.notes) == count


def test_to_dict_exposes_budget_exhausted_ids(tmp_path, monkeypatch):
    """留痕字段必须可持久化（debug 产物契约）。"""
    pack = build_writing_ammo(
        [],
        audience="泛读者",
        goal="写作",
        allow_on_demand_analyze=False,
        allow_body_analyze=False,
    )
    d = pack.to_dict()
    assert "analyze_budget_exhausted_ids" in d
    assert d["analyze_budget_exhausted_ids"] == []
    # 必须可 JSON 序列化
    json.dumps(d)
