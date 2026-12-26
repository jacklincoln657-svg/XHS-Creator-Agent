"""P0 修复的回归测试（渲染层 + 材料复用接线）。

覆盖三条 P0：
  · P0-1 来源优先的截断顺序：URL 与原文摘录不被尾部截断吃掉
  · P0-2 冲突段保底：线索段不得把冲突段整段挤掉
  · P0-3 existing_fact_block 契约：SKIP 复用 / 失败兜底 / 合并不丢来源

全部离线：不联网、不调 LLM。
"""

from __future__ import annotations

import re

import pytest

from app.models.external_facts import (
    DECISION_REQUIRED,
    DECISION_SKIP,
    ExternalFactBlock,
    ExternalFactItem,
    ExternalSource,
    ResearchNeedAssessmentResult,
)
from app.services.material_blocks import (
    build_content_findings_reference_block,
    build_external_reference_block,
    compose_external_reference_material,
)

URL_RE = re.compile(r"https?://[^\s—]+")


def _src(url: str, title: str = "来源", excerpt: str = "这是一段原文摘录内容") -> ExternalSource:
    return ExternalSource(
        title=title,
        url=url,
        source_type="official",
        relevant_excerpt=excerpt,
        kind="page_excerpt",
    )


def _urls(text: str) -> list:
    return URL_RE.findall(text)


# ══════════════════════════════════════════════════════════════
# P0-1：来源优先，不被尾部截断吃掉
# ══════════════════════════════════════════════════════════════
def test_weak_item_keeps_url_and_excerpt_under_budget():
    """弱条目在预算紧张时，URL 与原文摘录必须仍在（结论摘要可被舍弃）。"""
    item = ExternalFactItem(
        claim_id="c1",
        claim="鹿乃的代表作清单",
        status="partial",
        conclusion="结论摘要很长" * 40,
        sources=[_src("https://example.com/avery/long/path/to/article", excerpt="原文内容" * 60)],
    )
    block = build_external_reference_block([item])
    assert "https://example.com/avery/long/path/to/article" in block
    assert "原文：" in block


def test_no_truncated_url_anywhere():
    """渲染结果里不得出现被腰斩的 URL（每个 URL 都要完整存在于原始数据）。"""
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="主张一",
            status="partial",
            conclusion="结论" * 50,
            sources=[
                _src("https://a.example.com/one", excerpt="摘录一" * 40),
                _src("https://b.example.com/two", excerpt="摘录二" * 40),
            ],
        ),
        ExternalFactItem(
            claim_id="c2",
            claim="主张二",
            status="unverified",
            conclusion="结论" * 50,
            sources=[_src("https://c.example.com/three", excerpt="摘录三" * 40)],
        ),
    ]
    block = build_external_reference_block(items)
    raw = {
        "https://a.example.com/one",
        "https://b.example.com/two",
        "https://c.example.com/three",
    }
    for u in _urls(block):
        assert u in raw, f"出现残缺 URL: {u}"


def test_excerpt_is_contiguous_not_chopped_head():
    """摘录必须是连续片段，不能是从头部硬切出来的碎片。"""
    item = ExternalFactItem(
        claim_id="c1",
        claim="主张",
        status="partial",
        conclusion="结论" * 80,
        sources=[
            _src(
                "https://example.com/x",
                excerpt="NEWS 2026.08.18 鹿乃开始VTuber活动。所属事务所已确认。目前共有11名所属艺人。……",
            )
        ],
    )
    block = build_external_reference_block([item])
    m = re.search(r"原文：(.+)", block)
    assert m, "应出现原文摘录"
    excerpt = m.group(1)
    # 不能以省略号开头（头部硬切的典型特征）
    assert not excerpt.startswith(("…", "...")), f"摘录被头切: {excerpt[:40]!r}"
    # 摘录应来自原文的开头（连续前缀），而不是中间某个片段
    assert excerpt.startswith("NEWS")


# ══════════════════════════════════════════════════════════════
# P0-2：冲突段保底
# ══════════════════════════════════════════════════════════════
def test_conflict_section_survives_leads_pressure():
    """线索段条目再多，冲突段也不能整段消失。"""
    leads = [
        ExternalFactItem(
            claim_id=f"l{i}",
            claim=f"线索主张{i}",
            status="partial",
            conclusion="结论摘要" * 30,
            sources=[_src(f"https://l{i}.example.com/page", excerpt="摘录" * 40)],
        )
        for i in range(6)
    ]
    conflict = ExternalFactItem(
        claim_id="c1",
        claim="存在互相矛盾的说法",
        status="conflicting",
        conclusion="双方说法并列",
        sources=[_src("https://conflict.example.com/page", excerpt="冲突原文" * 10)],
    )
    block = build_external_reference_block(leads + [conflict])

    assert "【冲突或不可用】" in block
    # 冲突段必须至少有一条真实条目
    lines = block.split("\n")
    idx = next(
        (i for i, ln in enumerate(lines) if ln.startswith("【冲突或不可用】")), -1
    )
    assert idx >= 0, "冲突段头缺失"
    entries = 0
    for ln in lines[idx + 1:]:
        if ln.startswith("【"):
            break
        if ln.lstrip().startswith("- ["):
            entries += 1
    assert entries >= 1, "冲突段没有任何条目"


def test_conflict_omission_is_explicit_when_budget_too_small():
    """预算实在放不下冲突条目时，必须写明省略条数，不能静默消失。"""
    leads = [
        ExternalFactItem(
            claim_id=f"l{i}",
            claim=f"线索主张{i}很长" * 10,
            status="partial",
            conclusion="结论摘要" * 60,
            sources=[_src(f"https://l{i}.example.com/page", excerpt="摘录" * 60)],
        )
        for i in range(8)
    ]
    conflict = ExternalFactItem(
        claim_id="c1",
        claim="互相矛盾的说法",
        status="conflicting",
        conclusion="双方说法并列",
    )
    block = build_external_reference_block(leads + [conflict], budget=700)
    assert "【冲突或不可用】" in block
    # 省略必须留痕
    assert "未能展示" in block or "省略" in block


def test_items_budget_split_does_not_starve_conflict():
    """线索段与冲突段共享额度：冲突段不会因线索段吃光预算而消失。"""
    leads = [
        ExternalFactItem(
            claim_id=f"l{i}",
            claim="线索" * 20,
            status="partial",
            conclusion="结论" * 40,
            sources=[_src(f"https://l{i}.example.com/p", excerpt="摘录" * 30)],
        )
        for i in range(10)
    ]
    conflict = [
        ExternalFactItem(
            claim_id=f"c{i}",
            claim=f"冲突主张{i}",
            status="unverified",
            conclusion="未取得依据",
        )
        for i in range(3)
    ]
    block = build_external_reference_block(leads + conflict)
    lines = block.split("\n")
    idx = next(
        (i for i, ln in enumerate(lines) if ln.startswith("【冲突或不可用】")), -1
    )
    assert idx >= 0
    entries = sum(
        1
        for ln in lines[idx + 1:]
        if ln.lstrip().startswith("- [")
        and not ln.startswith("【")
    )
    assert entries >= 1


# ══════════════════════════════════════════════════════════════
# P0-3：existing_fact_block 契约
# ══════════════════════════════════════════════════════════════
def _existing_block() -> ExternalFactBlock:
    return ExternalFactBlock(
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="已有主张",
                status="partial",
                conclusion="已有结论",
                sources=[
                    ExternalSource(
                        title="已有来源",
                        url="https://existing.example.com/page",
                        relevant_excerpt="已有原文摘录",
                        kind="page_excerpt",
                    )
                ],
            )
        ]
    )


def _patch_research(monkeypatch, decision, research_impl):
    """打桩 Assessment 与 ReAct（不打桩则真的会联网）。"""
    import app.services.external_research_service as ers
    import app.services.research_need_assessment as rna

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True, decision=decision, reason="测试", research_targets=[]
        )

    monkeypatch.setattr(rna, "assess_research_need", fake_assess)
    monkeypatch.setattr(ers, "run_external_research", research_impl)


def test_skip_renders_existing_block_instead_of_empty(monkeypatch):
    """SKIP + 已有材料 → 渲染已有材料，不是空块；且不触发 ReAct。"""
    import app.services.writing_ammo as wa

    calls = {"n": 0}

    def boom(*a, **kw):
        calls["n"] += 1
        raise AssertionError("SKIP 不应触发 ReAct")

    _patch_research(monkeypatch, DECISION_SKIP, boom)
    pack = wa.build_writing_ammo(
        [],
        topic="鹿乃",
        angle="代表作",
        goal="写稿",
        enable_external_research=True,
        external_research_kwargs={"existing_fact_block": _existing_block()},
    )
    assert calls["n"] == 0
    assert pack.external_reference_block, "SKIP 时应渲染已有材料"
    assert "https://existing.example.com/page" in pack.external_reference_block
    assert "external_research:reused_existing_fact_block" in pack.degraded


def test_skip_without_existing_block_stays_empty(monkeypatch):
    """没有已有材料时，SKIP 仍然交出空块（行为不变）。"""
    import app.services.writing_ammo as wa

    _patch_research(monkeypatch, DECISION_SKIP, lambda *a, **kw: None)
    pack = wa.build_writing_ammo(
        [], topic="x", angle="y", goal="z", enable_external_research=True
    )
    assert pack.external_reference_block == ""
    assert "external_research:skipped" in pack.degraded


def test_research_failure_falls_back_to_existing_block(monkeypatch):
    """新一轮研究失败/超时 → 退回已有材料，不静默丢弃。"""
    import app.services.writing_ammo as wa

    def boom(*a, **kw):
        raise RuntimeError("network down")

    _patch_research(monkeypatch, DECISION_REQUIRED, boom)
    pack = wa.build_writing_ammo(
        [],
        topic="鹿乃",
        angle="代表作",
        goal="写稿",
        enable_external_research=True,
        external_research_kwargs={"existing_fact_block": _existing_block()},
    )
    assert pack.external_reference_block, "失败后应回退到已有材料"
    assert "https://existing.example.com/page" in pack.external_reference_block
    assert "external_research:fallback_to_existing_fact_block" in pack.degraded


def test_merge_keeps_old_sources_not_overwritten(monkeypatch):
    """新结果不得静默覆盖旧来源：同 id 合并后新旧来源都在。"""
    import app.services.writing_ammo as wa

    old_block = ExternalFactBlock(
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="旧主张",
                status="partial",
                conclusion="旧结论",
                sources=[
                    ExternalSource(
                        title="旧来源",
                        url="https://old.example.com/x",
                        relevant_excerpt="旧摘录",
                    )
                ],
            )
        ]
    )
    new_block = ExternalFactBlock(
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="新主张",
                status="partial",
                conclusion="新结论",
                sources=[
                    ExternalSource(
                        title="新来源",
                        url="https://new.example.com/y",
                        relevant_excerpt="新摘录",
                    )
                ],
            )
        ]
    )

    def fake_research(*a, **kw):
        return new_block

    _patch_research(monkeypatch, DECISION_REQUIRED, fake_research)
    pack = wa.build_writing_ammo(
        [],
        topic="鹿乃",
        angle="代表作",
        goal="写稿",
        enable_external_research=True,
        external_research_kwargs={"existing_fact_block": old_block},
    )
    text = pack.external_reference_block
    assert "https://new.example.com/y" in text
    assert "https://old.example.com/x" in text, "旧来源被静默覆盖了"
    assert "external_research:merged_existing_fact_block" in pack.degraded


def test_merge_keeps_items_only_in_old_block():
    """新块没覆盖到的旧条目必须保留。"""
    import app.services.writing_ammo as wa

    old_block = ExternalFactBlock(
        items=[
            ExternalFactItem(claim_id="c9", claim="只有旧块有的主张", status="partial")
        ]
    )
    new_block = ExternalFactBlock(
        items=[
            ExternalFactItem(claim_id="c1", claim="新主张", status="partial")
        ]
    )
    merged, _drifts = wa._merge_fact_blocks(old_block, new_block)
    ids = [i.claim_id for i in merged.items]
    assert "c9" in ids
    assert "c1" in ids


# ══════════════════════════════════════════════════════════════
# Direct 转发
# ══════════════════════════════════════════════════════════════
def test_direct_forwards_existing_fact_block():
    """Direct 必须把已有材料与外研参数真的传下去。"""
    from app.services.direct.writer_service import _build_external_research_kwargs

    block = _existing_block()
    kw = _build_external_research_kwargs(
        existing_fact_block=block, extra_kwargs={"timeout_sec": 42}
    )
    assert kw["existing_fact_block"] is block
    assert kw["timeout_sec"] == 42
    # 没有已有材料时不注入空键
    assert "existing_fact_block" not in _build_external_research_kwargs()


def test_direct_pipeline_signature_accepts_existing_block():
    """Direct 流水线签名接受已有材料参数（接线存在的保证）。"""
    import inspect

    from app.services.direct.writer_service import run_direct_content_pipeline

    params = inspect.signature(run_direct_content_pipeline).parameters
    assert "existing_fact_block" in params
    assert "external_research_kwargs" in params


# ══════════════════════════════════════════════════════════════
# 组合渲染
# ══════════════════════════════════════════════════════════════
def test_compose_keeps_both_sections_urls():
    """findings + items 同时存在时，两段的 URL 都要活下来。"""
    from app.models.external_facts import ContentFinding

    block = ExternalFactBlock(
        content_findings=[
            ContentFinding(
                direction_id="d1",
                direction="方向一",
                finding="发现一",
                support_status="partial",
                sources=[
                    ExternalSource(
                        title="发现来源",
                        url="https://finding.example.com/a",
                        relevant_excerpt="发现原文" * 20,
                        kind="search_snippet",
                    )
                ],
            )
        ],
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="核验主张",
                status="partial",
                conclusion="结论" * 30,
                sources=[
                    ExternalSource(
                        title="核验来源",
                        url="https://item.example.com/b",
                        relevant_excerpt="核验原文" * 20,
                        kind="page_excerpt",
                    )
                ],
            )
        ],
    )
    text = compose_external_reference_material(block, for_writer=True)
    assert "https://finding.example.com/a" in text, "findings 段的 URL 丢了"
    assert "https://item.example.com/b" in text, "items 段的 URL 丢了"


# ══════════════════════════════════════════════════════════════
# 合并守卫：同 ID 但主张实质变化时不得合并来源
# ══════════════════════════════════════════════════════════════
def _claim_item(cid: str, claim: str, url: str) -> ExternalFactItem:
    return ExternalFactItem(
        claim_id=cid,
        claim=claim,
        status="partial",
        sources=[_src(url, title=claim)],
    )


def test_merge_same_claim_different_wording_still_merges():
    """同一主张的书写差异（空格/标点/全半角）不算漂移 → 正常并集。"""
    import app.services.writing_ammo as wa

    old = _claim_item("c1", "鹿乃的代表作归属", "https://old.example.com/x")
    new = _claim_item("c1", "  鹿乃的代表作归属。 ", "https://new.example.com/y")
    merged, drifts = wa._merge_fact_blocks(
        ExternalFactBlock(items=[old]), ExternalFactBlock(items=[new])
    )
    assert len(merged.items) == 1, "书写差异被误判成漂移"
    urls = [s.url for s in merged.items[0].sources]
    assert "https://old.example.com/x" in urls
    assert "https://new.example.com/y" in urls
    assert not drifts, f"不应产生漂移记录：{drifts}"


def test_merge_claim_drift_keeps_two_independent_items():
    """同 ID、主张实质变化 → 保留两条，旧来源不得串到新主张下。"""
    import app.services.writing_ammo as wa

    old = _claim_item("c1", "鹿乃的代表作归属", "https://old.example.com/x")
    new = _claim_item("c1", "《春に落ちて》的原唱归属", "https://new.example.com/y")
    merged, drifts = wa._merge_fact_blocks(
        ExternalFactBlock(items=[old]), ExternalFactBlock(items=[new])
    )
    assert len(merged.items) == 2, "漂移后必须保留两条独立记录"

    by_id = {i.claim_id: i for i in merged.items}
    assert "c1" in by_id and "c1#2" in by_id, f"派生 ID 缺失：{list(by_id)}"

    # 旧来源只挂在旧主张下
    old_urls = [s.url for s in by_id["c1"].sources]
    assert old_urls == ["https://old.example.com/x"], f"旧来源串线了：{old_urls}"
    assert by_id["c1"].claim == "鹿乃的代表作归属"

    # 新来源只挂在新主张下
    new_urls = [s.url for s in by_id["c1#2"].sources]
    assert new_urls == ["https://new.example.com/y"], f"新来源串线了：{new_urls}"
    assert by_id["c1#2"].claim == "《春に落ちて》的原唱归属"

    # 留痕
    assert len(drifts) == 1
    assert drifts[0]["claim_id"] == "c1"
    assert drifts[0]["derived_claim_id"] == "c1#2"
    assert "代表作归属" in drifts[0]["old_claim"]
    assert "原唱归属" in drifts[0]["new_claim"]


def test_merge_repeated_drift_derives_unique_ids_without_crossing():
    """多次同 ID 漂移 → 派生 ID 不碰撞，且来源始终不串线。"""
    import app.services.writing_ammo as wa

    items, drifts = wa._merge_items(
        [_claim_item("c1", "主张A", "https://a.example.com")],
        [
            _claim_item("c1", "主张B", "https://b.example.com"),
            _claim_item("c1", "主张C", "https://c.example.com"),
        ],
        guard_claim_drift=True,
    )
    ids = [i.claim_id for i in items]
    assert ids == ["c1", "c1#2", "c1#3"], f"派生 ID 异常：{ids}"
    assert len(set(ids)) == len(ids), "派生 ID 碰撞"

    url_by_claim = {i.claim: [s.url for s in i.sources] for i in items}
    assert url_by_claim["主张A"] == ["https://a.example.com"]
    assert url_by_claim["主张B"] == ["https://b.example.com"]
    assert url_by_claim["主张C"] == ["https://c.example.com"]
    assert len(drifts) == 2


def test_merge_claim_drift_recorded_in_degraded_and_meta():
    """漂移留痕必须同时进入 research_meta 与 pack.degraded，且不被覆盖。"""
    import app.services.writing_ammo as wa

    old = _claim_item("c1", "鹿乃的代表作归属", "https://old.example.com/x")
    new = _claim_item("c1", "《春に落ちて》的原唱归属", "https://new.example.com/y")
    merged, _drifts = wa._merge_fact_blocks(
        ExternalFactBlock(items=[old]), ExternalFactBlock(items=[new])
    )
    assert "merge_claim_drift" in merged.research_meta
    assert merged.research_meta["merge_claim_drift"][0]["claim_id"] == "c1"

    # 走完整路径，确认 degraded 里留下痕迹
    import app.services.external_research_service as ers
    import app.services.research_need_assessment as rna
    from app.models.external_facts import ResearchNeedAssessmentResult

    def _fake_assess(**kw):
        return ResearchNeedAssessmentResult(decision=DECISION_REQUIRED, ok=True, reason="r")

    def _fake_research(**kw):
        return ExternalFactBlock(items=[new])

    old_block = ExternalFactBlock(items=[old])
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(rna, "assess_research_need", _fake_assess)
        monkey.setattr(ers, "run_external_research", _fake_research)
        pack = wa.build_writing_ammo(
            [],
            topic="鹿乃",
            angle="代表作",
            goal="写稿",
            enable_external_research=True,
            external_research_kwargs={"existing_fact_block": old_block},
        )
    finally:
        monkey.undo()

    drift_lines = [d for d in pack.degraded if d.startswith("merge_claim_drift:")]
    assert drift_lines, f"degraded 里没有漂移留痕：{pack.degraded}"
    assert "c1" in drift_lines[0]
    assert "c1#2" in drift_lines[0]
