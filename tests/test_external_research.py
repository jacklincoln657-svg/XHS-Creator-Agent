# -*- coding: utf-8 -*-
"""外部事实研究（第三材料通道）单元测试。

覆盖：
  · 研究开关默认关闭 → **不产生任何网络/LLM 调用**（23 处调用方安全）
  · 触发规则：规则类命中 / 主观体验类不命中
  · 预算硬闸：全局上限、per-claim 分桶、claim_id 归属校验
  · 证据收集器：工具成功即写入，与 Agent 是否提交无关
  · 状态分离：事实级 status ≠ 任务级 status
  · 材料块：Writer/Strategy 上下文含外部块；向后兼容
  · 来源分类：二手/伪官方域名不得判为 official
  · SSRF：初始 URL 与重定向后地址都要校验
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.models.external_facts import (
    ContentFinding,
    ExternalFactBlock,
    ExternalFactItem,
    ExternalSource,
    FACT_STATUS_PARTIAL,
    FACT_STATUS_SUPPORTED,
    FACT_STATUS_UNVERIFIED,
    TASK_STATUS_BUDGET_EXHAUSTED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_PARTIAL,
    TASK_STATUS_SKIPPED,
)
from app.services.external_research_service import (
    BudgetExceeded,
    EvidenceCollector,
    ResearchBudget,
    SharedModelCallLedger,
    SharedModelCallLedgerExceeded,
    _build_findings_from_collector,
    _build_items_from_collector,
    _build_shared_ledger_middleware,
    _build_tools,
    _collector_digest_for_wrapup,
    _mount_finish_observability,
    _serialize_tail_messages,
    _sha256_text,
    _split_submission,
    decide_wrapup,
    detect_trigger,
    finish_output_contract_text,
    has_collected_material,
    has_readable_evidence,
    normalize_directions,
    run_external_research,
    wrapup_system_prompt,
)
from app.services.external_web_client import (
    classify_source_type,
    url_allowed,
)
from app.services.material_blocks import (
    DEFAULT_EXTERNAL_BLOCK_BUDGET,
    EXTERNAL_BLOCK_HEADER,
    build_external_reference_block,
    merge_material_blocks,
    merge_strategy_insight_blocks,
)


# ── 1. 研究开关默认关闭 ────────────────────────────────────────────────
def test_build_writing_ammo_default_does_not_call_research(monkeypatch):
    """默认（不传 enable_external_research）时**绝不能**触发外部研究或 Assessment。"""
    import app.services.writing_ammo as wa

    called = {"research": 0, "assess": 0}

    def boom_research(*a, **kw):
        called["research"] += 1
        raise AssertionError("外部研究不应被调用")

    def boom_assess(*a, **kw):
        called["assess"] += 1
        raise AssertionError("Assessment 不应被调用")

    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", boom_research
    )
    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", boom_assess
    )

    pack = wa.build_writing_ammo(
        [],
        topic="大麦购票流程",
        angle="购票前设置",
        goal="写教程",
    )
    assert called["research"] == 0
    assert called["assess"] == 0
    assert pack.external_reference_block == ""
    assert "empty_notes" in pack.degraded


def test_build_writing_ammo_research_enabled_but_fails_does_not_break(monkeypatch):
    """研究异常必须被隔离：Writer 照常拿材料，只是外部块为空。"""
    import app.services.writing_ammo as wa
    from app.models.external_facts import (
        DECISION_REQUIRED,
        ResearchNeedAssessmentResult,
        ResearchTarget,
    )

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_REQUIRED,
            reason="need facts",
            research_targets=[ResearchTarget(claim="购票实名规则是什么")],
        )

    def boom(*a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", boom
    )

    pack = wa.build_writing_ammo(
        [],
        topic="大麦购票流程",
        angle="购票前设置",
        goal="写教程",
        enable_external_research=True,
    )
    assert pack.external_reference_block == ""
    assert any(d.startswith("external_research_fail:") for d in pack.degraded)


# ── 2. 触发规则 ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text,expect_hit",
    [
        ("大麦购票流程怎么操作", True),
        ("最新票价多少钱", True),
        ("实名制限购规则", True),
        ("2026年新政策", True),
        ("搬到新城市半年的真实感受", False),
        ("一个人生活的松弛感与心情", False),
        ("今天emo了", False),
    ],
)
def test_detect_trigger(text, expect_hit):
    hits = detect_trigger(text, "", "")
    assert bool(hits) is expect_hit, f"{text} -> {hits}"


def test_detect_trigger_empty():
    assert detect_trigger("", "", "") == []


@pytest.mark.parametrize(
    "desc,topic,angle,goal,expect",
    [
        ("教程-购票流程", "大麦网买演唱会门票的完整购票流程", "购票前设置与下单实操",
         "写一篇面向第一次在大麦买票的用户的小红书购票教程", True),
        ("教程-手机操作", "iPhone 怎么把照片存到 iCloud 空间", "从相册设置一步步讲",
         "写一篇 iPhone 照片备份教程", True),
        ("教程-外卖优惠", "美团外卖怎么领神券券包最划算", "领券路径与使用时机",
         "写一篇外卖薅券攻略", True),
        ("规则-资格", "考研报名对应届生身份有什么要求", "报名条件与流程",
         "写一篇考研报名条件说明帖", True),
        ("政务-医保备案", "医保异地就医备案后怎么报销", "备案流程与报销材料",
         "写一篇讲清异地就医备案与报销流程的实用笔记", True),
        ("政务-社保办理", "灵活就业人员社保缴费怎么办理", "参保登记与缴费方式",
         "写一篇灵活就业参保办理说明", True),
        ("规则-时效", "2026 年个人所得税专项附加扣除标准有变化吗", "政策变化对比",
         "写一篇个税政策解读", True),
        ("价格权益", "airline 会员权益升级后有哪些变化", "权益对比",
         "写一篇会员权益对比笔记", True),
        ("共鸣-独居", "搬到新城市半年后的真实感受", "一个人生活的松弛感",
         "写一篇共鸣向的独居生活分享", False),
        ("共鸣-emo", "今天上班好累什么都不想干", "情绪与自我对话",
         "写一篇情绪共鸣帖", False),
        ("观点-动漫", "龙珠孙悟空形态变化里的人设感", "从表情看性格",
         "写一篇分享帖聊聊悟空不同形态的性格变化感受", False),
        ("审美-穿搭", "今年秋冬通勤穿搭怎么选颜色", "配色与质感",
         "写一篇穿搭分享", False),
        ("回忆-旅行", "去年在青海湖的那趟自驾", "风景与人",
         "写一篇旅行回忆", False),
    ],
)
def test_detect_trigger_matrix(desc, topic, angle, goal, expect):
    """触发器矩阵：规则类必命中，主观体验类必不命中。"""
    hits = detect_trigger(topic, angle, goal)
    assert bool(hits) is expect, f"{desc}: hits={hits} expect={expect}"


def test_detect_trigger_time_needs_change_semantics():
    """时效词单独出现不够，必须与变化语义共现。"""
    # 「政策」本身命中 policy_law 是对的；这里只断言**时效**不误命中
    assert "time_sensitive" not in detect_trigger("最新政策", "", "")
    assert "time_sensitive" in detect_trigger("最新政策有调整", "", "")


def test_run_external_research_skips_when_not_triggered():
    """未触发时**不联网**（不设 force），直接返回 skipped。"""
    block = run_external_research(
        topic="搬到新城市半年的真实感受",
        angle="一个人生活的松弛感",
        task_goal="写共鸣向分享",
    )
    assert block.status == TASK_STATUS_SKIPPED
    assert block.items == []
    assert block.research_meta.get("reason") == "no_external_fact_gap_triggered"


# ── 3. 预算硬闸 ────────────────────────────────────────────────────────
def test_budget_global_search_limit():
    b = ResearchBudget(web_search_limit=2, valid_claim_ids=("c1",))
    b.consume_search("c1")
    b.consume_search("c1")
    with pytest.raises(BudgetExceeded):
        b.consume_search("c1")


def test_budget_per_claim_bucket():
    """全局还有余额，但单目标配额用尽 → 仍拒绝。"""
    b = ResearchBudget(
        web_search_limit=10,
        per_claim_search=1,
        valid_claim_ids=("c1", "c2"),
    )
    b.consume_search("c1")
    with pytest.raises(BudgetExceeded):
        b.consume_search("c1")
    # 另一个目标仍有配额
    b.consume_search("c2")


def test_budget_rejects_unknown_claim_id():
    """claim_id 必须属于当前任务。"""
    b = ResearchBudget(valid_claim_ids=("c1",))
    with pytest.raises(BudgetExceeded):
        b.consume_search("cX")


def test_budget_rejects_empty_claim_id():
    b = ResearchBudget(valid_claim_ids=("c1",))
    with pytest.raises(BudgetExceeded):
        b.consume_fetch("")


def test_budget_expired_blocks_tools():
    b = ResearchBudget(timeout_sec=0.0, valid_claim_ids=("c1",))
    with pytest.raises(BudgetExceeded):
        b.consume_search("c1")


# ── 4. 证据收集器 ──────────────────────────────────────────────────────
def test_evidence_collector_records_by_claim():
    c = EvidenceCollector()
    c.add({"claim_id": "c1", "kind": "search_snippet", "url": "u1"})
    c.add({"claim_id": "c2", "kind": "page_excerpt", "url": "u2"})
    c.add({"claim_id": "c1", "kind": "page_excerpt", "url": "u3"})

    assert len(c.by_claim("c1")) == 2
    assert len(c.by_claim("c2")) == 1
    assert c.count("search_snippet") == 1
    assert c.count("page_excerpt") == 2
    assert c.has_submission() is False


def test_evidence_collector_submission():
    c = EvidenceCollector()
    assert c.has_submission() is False
    c.submission = [{"claim_id": "c1"}]
    assert c.has_submission() is True


# ── 5. 状态分离 ────────────────────────────────────────────────────────
def test_fact_status_and_task_status_are_separate():
    """任务级状态与事实级状态互不混用。"""
    block = ExternalFactBlock(
        status=TASK_STATUS_BUDGET_EXHAUSTED,
        items=[
            ExternalFactItem(claim_id="c1", status=FACT_STATUS_SUPPORTED),
            ExternalFactItem(claim_id="c2", status=FACT_STATUS_UNVERIFIED),
        ],
    )
    assert block.status == TASK_STATUS_BUDGET_EXHAUSTED
    assert block.items[0].status == FACT_STATUS_SUPPORTED
    assert block.items[1].status == FACT_STATUS_UNVERIFIED


def test_task_status_values():
    from app.models.external_facts import TASK_STATUSES

    assert TASK_STATUS_COMPLETED in TASK_STATUSES
    assert TASK_STATUS_PARTIAL in TASK_STATUSES
    assert TASK_STATUS_BUDGET_EXHAUSTED in TASK_STATUSES
    assert TASK_STATUS_SKIPPED in TASK_STATUSES
    # 任务级状态不含事实级
    assert FACT_STATUS_SUPPORTED not in TASK_STATUSES
    assert FACT_STATUS_PARTIAL in TASK_STATUSES  # 两个命名空间各有 partial，语义不同


# ── 6. 材料块 ──────────────────────────────────────────────────────────
def _items() -> List[ExternalFactItem]:
    return [
        ExternalFactItem(
            claim_id="c1",
            claim="大麦支持预填观演人信息",
            status=FACT_STATUS_SUPPORTED,
            conclusion="官方政策说明可提前添加观演人实名信息",
            sources=[
                ExternalSource(
                    title="大麦帮助中心",
                    url="https://help.damai.cn/helpPage.htm?pageId=109",
                    source_type="official",
                    relevant_excerpt="可提前添加常用观演人实名信息",
                )
            ],
            scope="大麦网 App",
        ),
        ExternalFactItem(
            claim_id="c2",
            claim="全平台强制实名制",
            status=FACT_STATUS_PARTIAL,
            conclusion="条款确认存在限购机制；实名制按项目而定",
            sources=[
                ExternalSource(
                    title="订票服务条款",
                    url="https://terms.alicdn.com/x",
                    source_type="official",
                    relevant_excerpt="超出限购张数的订单属于异常订购",
                )
            ],
            limitations=["未给出统一张数上限"],
        ),
        ExternalFactItem(
            claim_id="c3",
            claim="解绑第三方导致权益降级",
            status=FACT_STATUS_UNVERIFIED,
            conclusion="未找到公开依据",
        ),
    ]


def test_external_block_contains_required_parts():
    b = build_external_reference_block(_items())
    assert EXTERNAL_BLOCK_HEADER in b
    assert "[official]" in b
    assert "https://help.damai.cn/helpPage.htm?pageId=109" in b
    assert "[supported]" in b
    # 弱状态条目的状态标签仍在（格式改为 [status｜仅供判断方向…]）
    assert "[partial" in b
    assert "[unverified" in b


def test_external_block_orders_supported_first():
    b = build_external_reference_block(_items())
    first, second = _split_two_sections(b)
    # supported 必须在第一段；partial / unverified 在第二段且保持原有相对顺序
    assert "[supported]" in first
    assert "[partial" not in first
    assert second.index("[partial") < second.index("[unverified")


def test_external_block_respects_budget():
    items = [
        ExternalFactItem(
            claim_id=f"c{i}",
            claim="x" * 200,
            status=FACT_STATUS_PARTIAL,
            conclusion="y" * 400,
            sources=[
                ExternalSource(
                    title="t" * 100,
                    url="https://x/" + "y" * 100,
                    source_type="official",
                    relevant_excerpt="z" * 400,
                )
            ],
        )
        for i in range(30)
    ]
    b = build_external_reference_block(items, budget=1000)
    assert len(b) <= 1050


def test_external_block_keeps_multiple_items_under_budget():
    """回归：早期实现把整块预算当第一条的额度 → 第一条吃光，后续全丢。

    症状：研究拿到了证据，但材料块只有占位句「未能保留任何条目」。
    现在必须**每条都能进块**（按条目均分额度）。
    """
    items = [
        ExternalFactItem(
            claim_id=f"c{i}",
            claim=f"主张{i}",
            status=FACT_STATUS_SUPPORTED,
            conclusion="结论" * 60,
            scope="适用范围" * 15,
            sources=[
                ExternalSource(
                    title="标题" * 10,
                    url="https://example.com/" + "a" * 60,
                    source_type="official",
                    relevant_excerpt="原文摘录" * 40,
                )
            ],
            limitations=["限制" * 30],
        )
        for i in range(3)
    ]
    b = build_external_reference_block(items)
    assert "未能保留任何条目" not in b, "块预算分配有回归：第一条吃光预算"
    # 三条都要在
    for i in range(3):
        assert f"主张{i}" in b, f"第 {i} 条被丢弃"
    assert len(b) <= DEFAULT_EXTERNAL_BLOCK_BUDGET + 5


def test_external_block_small_budget_reports_instead_of_silent_drop():
    """预算过小到一条都放不下时，必须明确说明，不能静默丢。"""
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="主张" * 50,
            status=FACT_STATUS_SUPPORTED,
            conclusion="结论" * 50,
        )
    ]
    b = build_external_reference_block(items, budget=60)
    assert EXTERNAL_BLOCK_HEADER in b
    assert "未能保留" in b or "主张" in b


def test_external_block_empty():
    b = build_external_reference_block([])
    assert EXTERNAL_BLOCK_HEADER in b


def test_merge_material_blocks_includes_external():
    b = build_external_reference_block(_items())
    t = merge_material_blocks("CONTENT", "AUDIENCE", b)
    assert EXTERNAL_BLOCK_HEADER in t
    assert t.index("CONTENT") < t.index("AUDIENCE") < t.index(EXTERNAL_BLOCK_HEADER)


def test_merge_material_blocks_backward_compatible():
    t = merge_material_blocks("CONTENT", "AUDIENCE")
    assert EXTERNAL_BLOCK_HEADER not in t


def test_merge_strategy_blocks_order():
    b = build_external_reference_block(_items())
    t = merge_strategy_insight_blocks("CONTENT", "AUDIENCE", "STYLE", b)
    assert (
        t.index("CONTENT")
        < t.index(EXTERNAL_BLOCK_HEADER)
        < t.index("STYLE")
        < t.index("AUDIENCE")
    )


def test_merge_strategy_blocks_backward_compatible():
    t = merge_strategy_insight_blocks("CONTENT", "AUDIENCE", "STYLE")
    assert EXTERNAL_BLOCK_HEADER not in t


# ── 6b. 两段式块：supported 可用 / 弱状态仅供判断方向 ─────────────────
# 背景：人工审稿（医保异地就医案例）发现 `[partial]` 条目与 `[supported]`
# 同格式渲染时，Writer 会摘出 partial 里「看起来确定」的那半句写进正文，
# 同时丢掉地域限定与未确认部分。修复：建块阶段就按**使用方式**分段。
# 三段：可直接陈述 / 线索性参考 / 冲突或不可用。
_WEAK_MARK = "仅供判断方向，不得作为正文结论"
_LEADS_SECTION_MARK = "【线索性参考】"
_CONFLICT_SECTION_MARK = "【冲突或不可用】"
_USABLE_SECTION_MARK = "【可直接陈述】"


def _split_two_sections(block: str) -> tuple:
    """按弱状态段头把块切成 (第一段, 第二段)。"""
    for mark in (_LEADS_SECTION_MARK, _CONFLICT_SECTION_MARK):
        idx = block.find(mark)
        if idx >= 0:
            return block[:idx], block[idx:]
    return block, ""


def test_external_block_supported_keeps_sources_and_excerpt():
    """第一段（supported）必须保留来源与原文摘录 —— 这是已验证有效的部分。"""
    b = build_external_reference_block(_items())
    first, _ = _split_two_sections(b)
    assert "[supported]" in first
    assert "[official]" in first
    assert "https://help.damai.cn/helpPage.htm?pageId=109" in first
    assert "原文：" in first


def test_external_block_weak_section_keeps_sources_and_excerpt():
    """线索性参考段**保留** URL 与原文摘录 —— 这是「放宽」的核心。

    与旧的严格口径相反：弱条目不再是「可用结论：无」的空壳，
    而是带出处、带原料的参考材料；使用边界由段标题与标签约束。
    """
    b = build_external_reference_block(_items())
    _, second = _split_two_sections(b)
    assert second, "线索性参考段应存在"
    assert "原文：" in second
    assert "https://" in second
    assert "terms.alicdn.com" in second


def test_external_block_weak_section_has_no_strong_tag():
    """线索性参考段**不得**出现「可作事实依据」这类强标签。"""
    b = build_external_reference_block(_items())
    _, second = _split_two_sections(b)
    assert "可作事实依据" not in second


def test_external_block_weak_section_shows_conclusion_with_clear_boundary():
    """线索性参考段**输出** conclusion 原文与来源摘录 —— 但必须带明确使用边界。

    旧的严格口径会抹掉结论（只剩「可用结论：无」的空壳），那正是
    「外研找到了材料、下游却觉得什么都没找到」的成因。现在保留原料与出处，
    由段标题 + 用法行约束 Writer 不得把它当成确定事实。
    """
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="手工报销所需材料清单及办理时限",
            status=FACT_STATUS_PARTIAL,
            conclusion=(
                "材料清单部分获得官方来源直接支持，但「办理时限」仅得到间接证据。"
                "材料方面：门诊费用报销材料为医药机构收费票据、门急诊费用清单、处方底方"
            ),
            sources=[
                ExternalSource(
                    title="福建省医疗保障局",
                    url="https://ybj.fujian.gov.cn/bsfw/x",
                    source_type="official",
                    relevant_excerpt="门诊费用报销材料为医药机构收费票据、门急诊费用清单",
                )
            ],
            scope="材料清单：福建省医保局与泉州市政务指南为代表的地方规定",
            limitations=["地方规定，非全国统一"],
        )
    ]
    b = build_external_reference_block(items)
    _, second = _split_two_sections(b)
    # 原料与出处保留
    assert "结论摘要" in second
    assert "原文：" in second
    assert "https://ybj.fujian.gov.cn/bsfw/x" in second
    # 但必须明确标出「不可当事实」的使用边界
    assert "线索性参考" in second
    assert "不得写成确定事实" in second
    # 事实级状态仍可见（Strategy 要据此判断口径差异）
    assert "[partial" in second


def test_external_block_weak_section_keeps_scope_untruncated():
    """第二段的适用范围**不得**截断到 60 字 —— 地域/版本限定正是关键信息。"""
    long_scope = (
        "材料清单来自江苏省扬州市2023年发布的零星（手工）报销办事指南，"
        "适用于该市参保人员；国家层面仅确认存在「规范手工报销」的要求，"
        "没有统一的材料清单版本，各统筹地区差异较大"
    )
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="某地材料清单",
            status=FACT_STATUS_PARTIAL,
            conclusion="部分支持",
            scope=long_scope,
        )
    ]
    b = build_external_reference_block(items)
    _, second = _split_two_sections(b)
    # 关键尾部限定必须保留
    assert "各统筹地区差异较大" in second
    assert "没有统一的材料清单版本" in second


def test_external_block_weak_section_carries_constraint_sentence():
    """线索性参考段必须带明确使用边界，否则 Writer 不知道该段不能当事实。"""
    b = build_external_reference_block(_items())
    _, second = _split_two_sections(b)
    assert _LEADS_SECTION_MARK in second
    assert "不得" in second
    assert "确定事实" in second or "不得写成确定事实" in second

def test_external_block_weak_section_status_visible():
    """第二段条目仍需标出支持程度（Strategy 要据此判断口径差异）。"""
    b = build_external_reference_block(_items())
    _, second = _split_two_sections(b)
    assert "[partial" in second
    assert "[unverified" in second


def test_external_block_weak_section_strips_example_lists_from_claim():
    """第二段的 claim 里也不能带举例清单。

    真实案例（医保异地就医）：claim 原文是
    「手工报销（无法直接结算时）所需材料清单及办理时限，**如发票、费用清单、病历、社保卡等**」
    ——后半截就是 Writer 抄进正文的东西，必须剥掉。
    """
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim=(
                "手工报销（无法直接结算时）所需材料清单及办理时限，"
                "如发票、费用清单、病历、社保卡等"
            ),
            status=FACT_STATUS_PARTIAL,
            conclusion="部分支持",
            scope="某省市地方规定",
        )
    ]
    b = build_external_reference_block(items)
    _, second = _split_two_sections(b)
    assert "发票" not in second
    assert "费用清单" not in second
    assert "病历" not in second
    assert "社保卡" not in second
    # 但仍要保留「在核验什么」，否则 Strategy 判断不出这是口径差异问题
    assert "材料清单" in second
    assert "办理时限" in second


def test_external_block_weak_section_keeps_plain_claim_intact():
    """没有举例的 claim 不应被误伤。"""
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="全平台强制实名制",
            status=FACT_STATUS_PARTIAL,
            conclusion="部分支持",
        )
    ]
    b = build_external_reference_block(items)
    _, second = _split_two_sections(b)
    assert "全平台强制实名制" in second


def test_external_block_two_sections_respect_budget():
    b = build_external_reference_block(_items())
    assert len(b) <= DEFAULT_EXTERNAL_BLOCK_BUDGET + 5


def test_external_block_only_weak_items_still_builds():
    """没有 supported 条目时，线索性参考段仍要能进块（不能整块丢失）。"""
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="某地材料清单",
            status=FACT_STATUS_PARTIAL,
            conclusion="部分支持",
            scope="某省市",
        )
    ]
    b = build_external_reference_block(items)
    assert EXTERNAL_BLOCK_HEADER in b
    assert _LEADS_SECTION_MARK in b
    assert "某省市" in b


def test_external_block_supported_unaffected_by_two_section_split():
    """回归：分段改造不得伤到 supported 段（12306 案例已验证有效的部分）。"""
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="12306退票费阶梯费率",
            status=FACT_STATUS_SUPPORTED,
            conclusion=(
                "开车前8天以上不收退票费；48小时以上不足8天按5%；"
                "24小时以上不足48小时按10%；不足24小时按20%"
            ),
            sources=[
                ExternalSource(
                    title="国铁集团通知",
                    url="https://kyfw.12306.cn/otn/gonggao/x",
                    source_type="official",
                    relevant_excerpt="开车前48小时以上、不足8天的，按票面价格5%计",
                )
            ],
            scope="境内旅客列车车票",
        ),
        ExternalFactItem(
            claim_id="c2",
            claim="某条 partial 主张",
            status=FACT_STATUS_PARTIAL,
            conclusion="部分支持",
        ),
    ]
    b = build_external_reference_block(items)
    first, second = _split_two_sections(b)
    assert "8天以上不收退票费" in first
    assert "5%" in first and "10%" in first and "20%" in first
    assert "原文：" in first
    assert "kyfw.12306.cn" in first
    assert second  # partial 段也在


def test_external_block_order_supported_before_weak():
    b = build_external_reference_block(_items())
    first, second = _split_two_sections(b)
    assert first.index("[supported]") < first.index("[partial]") \
        if "[partial]" in first else True
    assert "[partial" not in first


# ── 7. 来源分类：二手/伪官方不得判为 official ─────────────────────────
@pytest.mark.parametrize(
    "url,expect_not_official",
    [
        ("https://bk.taobao.com/k/damaiwang_212/x.html", True),
        ("https://m.bj.bendibao.com/news/1.html", True),
        ("https://kuku.baidu.com/landing/tscp_doc/1", True),
        ("https://market.goapk.com/pkg/damai", True),
        ("https://zhuanlan.zhihu.com/p/1", True),
    ],
)
def test_secondary_sources_not_official(url, expect_not_official):
    assert classify_source_type(url) != "official"


@pytest.mark.parametrize(
    "url",
    [
        "https://help.damai.cn/helpPage.htm?pageId=111",
        "https://detail.damai.cn/item.htm?id=1",
        "https://terms.alicdn.com/legal-agreement/terms/x",
        "https://www.gov.cn/zhengce/",
        "https://www.12306.cn/index/",
    ],
)
def test_official_sources_detected(url):
    assert classify_source_type(url) == "official"


# ── 8. SSRF ───────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://localhost:8080/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "ftp://example.com/x",
        "",
    ],
)
def test_ssrf_blocks_dangerous_urls(url):
    assert url_allowed(url) is False


def test_ssrf_allows_normal_https():
    assert url_allowed("https://help.damai.cn/helpPage.htm?pageId=1") is True


# ── 9. 阶段 2：内容方向 + 内容优先预算 ────────────────────────────────
def test_normalize_directions_assigns_stable_ids():
    dirs = normalize_directions(
        [
            {"direction": "代表作品", "priority": "high", "purpose": "入门"},
            {"direction": "音乐特色", "priority": "medium"},
        ]
    )
    assert [d["direction_id"] for d in dirs] == ["d1", "d2"]
    assert dirs[0]["priority"] == "high"


def test_budget_content_first_blocks_claim_when_direction_unmet():
    """high d* 尚未 search 且剩余配额刚好只够 d* 时，拒绝 c* 抢占。"""
    b = ResearchBudget(
        web_search_limit=1,
        per_claim_search=2,
        valid_target_ids=("d1", "c1"),
        priority_direction_ids=("d1",),
    )
    with pytest.raises(BudgetExceeded) as ei:
        b.consume_search("c1")
    assert "CONTENT_FIRST" in str(ei.value)
    # d* 可以先搜
    b.consume_search("d1")
    # 全局已用尽
    with pytest.raises(BudgetExceeded):
        b.consume_search("c1")


def test_budget_allows_claim_when_direction_already_searched():
    b = ResearchBudget(
        web_search_limit=4,
        per_claim_search=2,
        valid_target_ids=("d1", "c1"),
        priority_direction_ids=("d1",),
    )
    b.consume_search("d1")
    b.consume_search("c1")


def test_split_submission_object_with_findings():
    # page_excerpt 须对应 Collector 可读抓取，否则不能保持 supported
    c = EvidenceCollector()
    readable = "2015年发行的主流出道单曲 Stella-rium 是动画主题曲。" * 2
    c.add(
        {
            "target_id": "c1",
            "kind": "page_excerpt",
            "title": "t",
            "url": "https://example.com/a",
            "snippet": readable,
        }
    )
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "discog",
            "url": "https://example.com/b",
            "snippet": readable,
        }
    )
    items, findings, advice = _split_submission(
        {
            "items": [
                {
                    "claim_id": "c1",
                    "claim": "发行年",
                    "status": "supported",
                    "conclusion": "2015",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://example.com/a",
                            "relevant_excerpt": readable,
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "direction": "代表作品",
                    "subject_label": "《Stella-rium》",
                    "finding": "2015 年主流出道单曲，动画片头曲",
                    "why_useful": "可作为新人第一首入口",
                    "usable_snippet": "《Stella-rium》是鹿乃于2015年发行的主流出道单曲。",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "discog",
                            "url": "https://example.com/b",
                            "relevant_excerpt": readable,
                            "kind": "page_excerpt",
                        }
                    ],
                    "open_questions": ["听感评价未充分研究"],
                }
            ],
            "research_advice": "可用出道曲作为入口",
        },
        collector=c,
    )
    assert len(items) == 1
    assert items[0].claim_id == "c1"
    assert items[0].status == FACT_STATUS_SUPPORTED
    assert len(findings) == 1
    assert findings[0].direction_id == "d1"
    assert findings[0].support_status == FACT_STATUS_SUPPORTED
    assert findings[0].subject_label == "《Stella-rium》"
    assert "听感" in findings[0].open_questions[0]
    assert advice.startswith("可用出道曲")


def test_split_submission_legacy_array_still_works():
    items, findings, advice = _split_submission(
        [{"claim_id": "c1", "claim": "x", "status": "partial", "conclusion": "y"}]
    )
    assert len(items) == 1
    assert findings == []
    assert advice == ""


def test_split_submission_keeps_multiple_findings_same_direction():
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d2",
                    "subject_label": "作品甲",
                    "finding": "a",
                    "support_status": "partial",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://example.com/a",
                            "relevant_excerpt": "甲相关",
                            "kind": "page_excerpt",
                        }
                    ],
                },
                {
                    "direction_id": "d2",
                    "subject_label": "作品乙",
                    "finding": "b",
                    "support_status": "partial",
                    "sources": [
                        {
                            "title": "t2",
                            "url": "https://example.com/b",
                            "relevant_excerpt": "乙相关",
                            "kind": "search_snippet",
                        }
                    ],
                },
            ],
        }
    )
    assert len(findings) == 2
    assert [f.direction_id for f in findings] == ["d2", "d2"]
    assert findings[0].subject_label == "作品甲"
    assert findings[1].subject_label == "作品乙"


def test_supported_without_excerpt_downgraded_to_unverified():
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "五阶段总论",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "empty",
                            "url": "https://example.com/x",
                            "relevant_excerpt": "  ",
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
        }
    )
    assert len(findings) == 1
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED


def test_parse_sources_missing_kind_defaults_to_search_snippet():
    from app.services.external_research_service import _parse_sources

    srcs = _parse_sources(
        [{"title": "t", "url": "https://example.com", "relevant_excerpt": "x"}]
    )
    assert len(srcs) == 1
    assert srcs[0].kind == "search_snippet"


def test_prompt_allows_multi_finding_same_direction():
    from app.services.external_research_service import load_research_prompt

    text = load_research_prompt()
    assert "同一 `direction_id`" in text or "同一 direction_id" in text
    assert "作品甲" in text and "作品乙" in text
    assert "禁止写成默认文章结构" in text
    assert "usable_snippet` **可选**" in text or "usable_snippet**可选" in text or "可选" in text


def test_run_external_research_directions_only_no_claims(monkeypatch):
    """仅有 content_directions 时也应启动，且不 generate_claims。"""
    from app.services import external_research_service as ers

    calls = {"gen": 0}

    def boom_gen(**kw):
        calls["gen"] += 1
        raise AssertionError("must not generate claims")

    class FakeAgent:
        def invoke(self, *_a, **_k):
            return {"messages": []}

    def fake_create_agent(**kwargs):
        return FakeAgent()

    monkeypatch.setattr(ers, "generate_claims", boom_gen)

    import langchain.agents as la
    import langchain.agents.middleware as lam

    monkeypatch.setattr(la, "create_agent", fake_create_agent)
    monkeypatch.setattr(
        lam, "ModelCallLimitMiddleware", lambda **kw: type("M", (), {})()
    )
    monkeypatch.setattr(
        "app.services.content_service.build_llm", lambda: object()
    )

    block = ers.run_external_research(
        topic="鹿乃",
        task_goal="入门介绍",
        content_directions=[
            {
                "direction": "梳理代表作品",
                "purpose": "新人入口",
                "expected_value": "曲目与背景",
                "priority": "high",
            }
        ],
        skip_trigger_gate=True,
        precomputed_claims=[],
        timeout_sec=5.0,
        web_search_limit=1,
        web_fetch_limit=1,
        model_call_limit=2,
    )
    assert calls["gen"] == 0
    assert block.research_meta.get("direction_count") == 1
    assert len(block.content_findings) >= 1
    assert block.content_findings[0].direction_id == "d1"
    assert "execution_timeline" in block.research_meta


def test_content_finding_model_fields():
    f = ContentFinding(
        direction_id="d1",
        finding="背景",
        why_useful="入口",
        support_status=FACT_STATUS_PARTIAL,
    )
    block = ExternalFactBlock(content_findings=[f], research_advice="三条路径")
    assert block.content_findings[0].finding == "背景"
    assert block.research_advice == "三条路径"


# ── 阶段 2.2：收束 / fallback / 覆盖 ───────────────────────────────────
def test_freeze_gathering_blocks_search_fetch_allows_finish():
    b = ResearchBudget(
        timeout_sec=30.0,
        web_search_limit=2,
        web_fetch_limit=2,
        valid_target_ids=("d1",),
    )
    c = EvidenceCollector()
    b.freeze_gathering()
    with pytest.raises(BudgetExceeded) as ei:
        b.consume_search("d1")
    assert "gathering frozen" in str(ei.value)
    with pytest.raises(BudgetExceeded):
        b.consume_fetch("d1")
    tools = _build_tools(b, c, finish_only=True)
    assert len(tools) == 1
    assert tools[0].name == "finish_research"
    out = tools[0].invoke(
        {
            "results_json": json.dumps(
                {
                    "items": [],
                    "content_findings": [
                        {
                            "direction_id": "d1",
                            "finding": "partial from wrapup",
                            "support_status": "partial",
                        }
                    ],
                },
                ensure_ascii=False,
            )
        }
    )
    assert "OK" in out
    assert c.has_submission() is True


def test_shared_ledger_middleware_enforces_total_limit():
    """账本在 before_model 记账（调用尝试），after_model 不再加计。"""
    ledger = SharedModelCallLedger(limit=2)
    mw = _build_shared_ledger_middleware(ledger)
    assert mw.before_model({}, None) is None
    assert ledger.used == 1
    assert mw.after_model({}, None) is None
    assert ledger.used == 1  # after 不加
    assert mw.before_model({}, None) is None
    assert ledger.used == 2
    with pytest.raises(SharedModelCallLedgerExceeded):
        mw.before_model({}, None)


def test_decide_wrapup_skips_expired_and_unknown_and_no_hard_stop():
    b = ResearchBudget(timeout_sec=60.0, valid_target_ids=("d1",))
    c = EvidenceCollector()
    ledger = SharedModelCallLedger(limit=8, used=2, reliable=True)
    assert decide_wrapup(budget=b, collector=c, ledger=ledger, agent_error="") == (
        "skipped_no_hard_stop"
    )

    b2 = ResearchBudget(timeout_sec=0.0, valid_target_ids=("d1",))
    c2 = EvidenceCollector()
    c2.add_event("fetch_rejected", "d1", reason="HARD_STOP: web_fetch budget exhausted")
    assert decide_wrapup(
        budget=b2, collector=c2, ledger=ledger, agent_error=""
    ) == "skipped_expired"

    ledger_bad = SharedModelCallLedger(limit=8, used=1, reliable=False)
    b3 = ResearchBudget(timeout_sec=60.0, web_fetch_limit=1, valid_target_ids=("d1",))
    b3.fetch_calls = 1
    assert decide_wrapup(
        budget=b3, collector=c2, ledger=ledger_bad, agent_error=""
    ) == "skipped_budget_unknown"

    ledger_full = SharedModelCallLedger(limit=8, used=8, reliable=True)
    assert decide_wrapup(
        budget=b3, collector=c2, ledger=ledger_full, agent_error=""
    ) == "skipped_no_remaining"

    assert decide_wrapup(
        budget=b3,
        collector=c2,
        ledger=SharedModelCallLedger(limit=8, used=3),
        agent_error="ModelCallLimitExceededError: run limit",
    ) == "skipped_primary_limit"


def test_decide_wrapup_proceed_when_hard_stop_and_budget_left():
    b = ResearchBudget(
        timeout_sec=120.0, web_fetch_limit=5, valid_target_ids=("d1",)
    )
    b.fetch_calls = 5
    c = EvidenceCollector()
    c.add_event(
        "fetch_rejected",
        "d1",
        reason="HARD_STOP: web_fetch budget exhausted (limit=5).",
    )
    ledger = SharedModelCallLedger(limit=14, used=10, reliable=True)
    assert decide_wrapup(budget=b, collector=c, ledger=ledger, agent_error="") == (
        "proceed"
    )


def test_material_semantics_snippet_vs_readable_vs_empty():
    from app.services.external_research_service import has_discovered_source

    assert has_collected_material([]) is False
    assert has_readable_evidence([]) is False

    snip = [{"kind": "search_snippet", "title": "t", "url": "https://ex.com", "snippet": "x" * 20}]
    assert has_collected_material(snip) is True
    assert has_readable_evidence(snip) is False

    empty_page = {
        "kind": "page_excerpt",
        "title": "某个网页",
        "url": "https://example.com",
        "snippet": "",
    }
    assert has_discovered_source([empty_page]) is True
    assert has_collected_material([empty_page]) is False
    assert has_readable_evidence([empty_page]) is False

    garbage = {
        "kind": "page_excerpt",
        "title": "kai",
        "url": "https://ex.com/a",
        "snippet": "\x00\x01\x02" * 30,
    }
    assert has_collected_material([garbage]) is False
    assert has_readable_evidence([garbage]) is False

    good = {
        "kind": "page_excerpt",
        "title": "wiki",
        "url": "https://ex.com/w",
        "snippet": "鹿乃は日本の歌手である。" * 5,
    }
    assert has_collected_material([good]) is True
    assert has_readable_evidence([good]) is True


def test_fallback_findings_readable_and_snippet_only_and_empty():
    directions = [
        {"direction_id": "d1", "direction": "背景", "expected_value": "v"},
        {"direction_id": "d2", "direction": "作品", "expected_value": "v"},
        {"direction_id": "d3", "direction": "风格", "expected_value": "v"},
    ]
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "鹿乃 - Wikipedia",
            "url": "https://ja.wikipedia.org/wiki/x",
            "snippet": "鹿乃（かの、12月24日生まれ）は日本の女性歌手。" * 4,
        }
    )
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "bad",
            "url": "https://ex.com/bin",
            "snippet": "\x00\x01\x02\x03" * 40,
        }
    )
    c.add(
        {
            "target_id": "d2",
            "kind": "search_snippet",
            "title": "线索A",
            "url": "https://ex.com/s",
            "snippet": "short",
        }
    )
    findings = _build_findings_from_collector(directions, c)
    by_id = {f.direction_id: f for f in findings}
    assert by_id["d1"].support_status == FACT_STATUS_PARTIAL
    assert "Wikipedia" in by_id["d1"].finding
    assert by_id["d1"].coverage_note == "collector_fallback"
    assert by_id["d1"].usable_snippet == ""
    # 垃圾 excerpt 不应作为正文段出现
    assert "\x00" not in by_id["d1"].finding
    assert by_id["d2"].support_status == FACT_STATUS_UNVERIFIED
    assert "搜索线索" in by_id["d2"].finding
    assert by_id["d3"].support_status == FACT_STATUS_UNVERIFIED
    assert "未取得" in by_id["d3"].finding
    assert has_collected_material(c.by_claim("d3")) is False


def test_fallback_claim_never_supported():
    claims = [{"claim_id": "c1", "claim": "某主张"}]
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "c1",
            "kind": "page_excerpt",
            "title": "src",
            "url": "https://ex.com/a",
            "snippet": "官方说明可提前添加观演人实名信息，详见帮助中心文档。" * 3,
        }
    )
    items = _build_items_from_collector(claims, c)
    assert items[0].status == FACT_STATUS_PARTIAL
    assert items[0].status != FACT_STATUS_SUPPORTED
    assert "collector_fallback" in (items[0].limitations[0] if items[0].limitations else "")


def test_tail_messages_unavailable_not_empty_list():
    msgs, status = _serialize_tail_messages(None)
    assert msgs is None
    assert status == "messages_unavailable"
    msgs2, status2 = _serialize_tail_messages({"messages": []})
    assert msgs2 is None
    assert status2 == "messages_unavailable"


def test_tail_messages_redacts_sensitive_query():
    class _Msg:
        type = "ai"
        content = "see https://ex.com/x?access_token=secret123&ok=1"
        tool_calls = None

    msgs, status = _serialize_tail_messages({"messages": [_Msg()]})
    assert status == "ok"
    assert msgs is not None
    blob = json.dumps(msgs, ensure_ascii=False)
    assert "secret123" not in blob
    # urlencode 后 *** 可能变成 %2A%2A%2A
    assert ("***" in blob) or ("%2A%2A%2A" in blob)


def test_coverage_empty_placeholder_not_material(monkeypatch):
    """无卡方向的占位 finding 不算 all_dirs_covered；fetch 触顶 → budget_exhausted。"""
    from app.services import external_research_service as ers

    class FakeAgent:
        def invoke(self, *_a, **_k):
            return {"messages": []}

    def fake_create_agent(**kwargs):
        return FakeAgent()

    import langchain.agents as la
    import langchain.agents.middleware as lam

    monkeypatch.setattr(la, "create_agent", fake_create_agent)
    monkeypatch.setattr(
        lam, "ModelCallLimitMiddleware", lambda **kw: type("M", (), {})()
    )
    monkeypatch.setattr("app.services.content_service.build_llm", lambda: object())

    # 手动预填 collector：通过 wrap tools? 更简单：spy run 后无法预填。
    # 改为直接测覆盖函数组合 + 构造 budget/collector 状态判定路径：
    # 使用 run 时在 FakeAgent.invoke 里往闭包 collector 写太难。
    # 这里测纯函数覆盖语义 + decide；完整 status 用小型手写仿真。
    directions = [
        {"direction_id": "d1", "direction": "a", "expected_value": ""},
        {"direction_id": "d3", "direction": "c", "expected_value": ""},
    ]
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "search_snippet",
            "title": "t",
            "url": "https://ex.com",
            "snippet": "hi",
        }
    )
    findings = _build_findings_from_collector(directions, c)
    assert len(findings) == 2
    assert has_collected_material(c.by_claim("d1")) is True
    assert has_collected_material(c.by_claim("d3")) is False
    all_dirs_covered = all(
        has_collected_material(c.by_claim(d["direction_id"])) for d in directions
    )
    assert all_dirs_covered is False


def test_run_meta_includes_finish_path_fields(monkeypatch):
    from app.services import external_research_service as ers

    class FakeAgent:
        def invoke(self, *_a, **_k):
            return {"messages": []}

    def fake_create_agent(**kwargs):
        return FakeAgent()

    import langchain.agents as la
    import langchain.agents.middleware as lam

    monkeypatch.setattr(la, "create_agent", fake_create_agent)
    monkeypatch.setattr(
        lam, "ModelCallLimitMiddleware", lambda **kw: type("M", (), {})()
    )
    monkeypatch.setattr("app.services.content_service.build_llm", lambda: object())

    block = ers.run_external_research(
        topic="鹿乃",
        task_goal="入门",
        content_directions=[
            {
                "direction": "背景",
                "purpose": "p",
                "expected_value": "v",
                "priority": "high",
            }
        ],
        skip_trigger_gate=True,
        precomputed_claims=[],
        timeout_sec=30.0,
        web_search_limit=1,
        web_fetch_limit=1,
        model_call_limit=4,
    )
    meta = block.research_meta
    assert meta.get("model_call_limit") == 4
    assert "model_calls_used" in meta
    assert "termination_reason" in meta
    assert "wrapup_result" in meta
    assert meta.get("agent_tail_status") in (
        "ok",
        "truncated",
        "messages_unavailable",
    )
    # FakeAgent 无 HARD_STOP → 应跳过 wrap-up
    assert meta.get("wrapup_attempted") is False
    assert meta.get("wrapup_result") == "skipped_no_hard_stop"
    assert meta.get("direction_execution_status", {}).get("d1") == "pending"
    assert meta.get("model_calls_semantics") == "langchain_before_model_attempts"


def test_supported_search_snippet_only_downgraded():
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "仅靠搜索摘要",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://example.com/x",
                            "relevant_excerpt": "搜索结果中的一段摘要，看起来很长。" * 3,
                            "kind": "search_snippet",
                        }
                    ],
                }
            ],
        }
    )
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED
    assert findings[0].sources[0].kind == "search_snippet"


def test_forged_page_excerpt_without_collector_fetch_downgraded():
    """模型自称 page_excerpt 但 Collector 无对应可读抓取 → 降级。"""
    items, findings, _ = _split_submission(
        {
            "items": [
                {
                    "claim_id": "c1",
                    "status": "supported",
                    "conclusion": "x",
                    "sources": [
                        {
                            "title": "fake",
                            "url": "https://example.com/forged",
                            "relevant_excerpt": "看起来像正文的伪造摘录文字。" * 4,
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
            "content_findings": [],
        }
    )
    assert items[0].status == FACT_STATUS_UNVERIFIED
    assert items[0].sources[0].kind == "search_snippet"


def test_unreadable_collector_page_cannot_back_supported():
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "bin",
            "url": "https://example.com/bin",
            "snippet": "\x00\x01\x02" * 40,
        }
    )
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "x",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "bin",
                            "url": "https://example.com/bin",
                            "relevant_excerpt": "\x00\x01\x02" * 40,
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED
    assert findings[0].sources[0].kind == "search_snippet"


def test_page_excerpt_substring_of_collector_body_passes():
    """真实正文中的有效摘录（含空白差异）可通过并支撑 supported。"""
    body = (
        "鹿乃于2015年发行主流出道单曲 Stella-rium，"
        "该曲用作电视动画片头主题曲，并收录于单曲盘中。"
    )
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "wiki",
            "url": "https://example.com/kano",
            "snippet": body,
        }
    )
    # 摘录是正文子串，但空白不同
    excerpt = "鹿乃于2015年发行主流出道单曲\nStella-rium，该曲用作电视动画片头主题曲"
    assert len(excerpt.replace("\n", " ")) >= 24
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "出道曲",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "wiki",
                            "url": "https://example.com/kano",
                            "relevant_excerpt": excerpt,
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].sources[0].kind == "page_excerpt"
    assert findings[0].support_status == FACT_STATUS_SUPPORTED


def test_same_url_forged_excerpt_downgraded():
    """同 URL 下伪造摘录（正文中不存在）必须降级，且不能支撑 supported。"""
    body = (
        "鹿乃于2015年发行主流出道单曲 Stella-rium，"
        "该曲用作电视动画片头主题曲，并收录于单曲盘中。"
    )
    forged = "该曲编曲由某某负责，录音于东京某某棚完成，并获得多项音乐奖。" * 2
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "wiki",
            "url": "https://example.com/kano",
            "snippet": body,
        }
    )
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "伪造制作信息",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "wiki",
                            "url": "https://example.com/kano",
                            "relevant_excerpt": forged,
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].sources[0].kind == "search_snippet"
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED


def test_url_mismatch_page_excerpt_downgraded():
    body = "鹿乃于2015年发行主流出道单曲 Stella-rium，该曲用作电视动画片头主题曲。" * 2
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "wiki",
            "url": "https://example.com/real",
            "snippet": body,
        }
    )
    excerpt = "鹿乃于2015年发行主流出道单曲 Stella-rium，该曲用作电视动画片头主题曲。"
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "x",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "other",
                            "url": "https://example.com/other",
                            "relevant_excerpt": excerpt,
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].sources[0].kind == "search_snippet"
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED


def test_too_short_generic_excerpt_cannot_pass_body_match():
    """极短通用摘录即使出现在正文中也不能仅凭子串命中通过。"""
    from app.services.external_research_service import (
        EXCERPT_BODY_MATCH_MIN_CHARS,
        _excerpt_matches_collector_body,
    )

    body = "鹿乃是日本的女性歌手，活动始于二零一零年前后。" * 3
    short = "女性歌手"  # 远短于门槛
    assert len(short) < EXCERPT_BODY_MATCH_MIN_CHARS
    assert short in body
    assert _excerpt_matches_collector_body(short, body) is False

    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "wiki",
            "url": "https://example.com/kano",
            "snippet": body,
        }
    )
    # 为过可读性门槛拼长，但仍是重复套话且整段不在正文中；另测「短而在正文」走纯函数即可
    padded_short_in_body = "女性歌手"  # 提交时会因过短匹配失败；同时可读性也可能不够
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "x",
                    "support_status": "supported",
                    "sources": [
                        {
                            "title": "wiki",
                            "url": "https://example.com/kano",
                            "relevant_excerpt": padded_short_in_body,
                            "kind": "page_excerpt",
                        }
                    ],
                }
            ],
        },
        collector=c,
    )
    assert findings[0].sources[0].kind == "search_snippet"
    assert findings[0].support_status == FACT_STATUS_UNVERIFIED


def test_finish_research_rejects_duplicate_submission():
    b = ResearchBudget(timeout_sec=30.0, valid_target_ids=("d1",))
    c = EvidenceCollector()
    tools = _build_tools(b, c, finish_only=True)
    payload = json.dumps(
        {"items": [], "content_findings": [{"direction_id": "d1", "finding": "a"}]},
        ensure_ascii=False,
    )
    assert "OK" in tools[0].invoke({"results_json": payload})
    second = tools[0].invoke({"results_json": payload})
    assert "already submitted" in second
    assert c.has_submission() is True


def test_per_target_hard_stop_affects_task_status(monkeypatch):
    """单目标配额 HARD_STOP + 未全覆盖 → budget_exhausted（全局配额仍可有剩余）。"""
    from app.services import external_research_service as ers

    class FakeAgent:
        def invoke(self, *_a, **_k):
            return {"messages": []}

    def fake_create_agent(**kwargs):
        return FakeAgent()

    import langchain.agents as la
    import langchain.agents.middleware as lam

    monkeypatch.setattr(la, "create_agent", fake_create_agent)
    monkeypatch.setattr(
        lam, "ModelCallLimitMiddleware", lambda **kw: type("M", (), {})()
    )
    monkeypatch.setattr("app.services.content_service.build_llm", lambda: object())

    # 劫持 EvidenceCollector，在 run 内注入 per-target HARD_STOP 事件
    real_collector_cls = ers.EvidenceCollector

    class InjectingCollector(real_collector_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.add(
                {
                    "target_id": "d1",
                    "kind": "search_snippet",
                    "title": "t",
                    "url": "https://ex.com",
                    "snippet": "线索文本非空",
                }
            )
            self.add_event(
                "search_rejected",
                "d2",
                reason=(
                    "HARD_STOP: per-target search quota exhausted for 'd2' (limit=2)."
                ),
            )

    monkeypatch.setattr(ers, "EvidenceCollector", InjectingCollector)

    block = ers.run_external_research(
        topic="鹿乃",
        task_goal="入门",
        content_directions=[
            {
                "direction": "背景",
                "purpose": "p",
                "expected_value": "v",
                "priority": "high",
            },
            {
                "direction": "作品",
                "purpose": "p",
                "expected_value": "v",
                "priority": "high",
            },
        ],
        skip_trigger_gate=True,
        precomputed_claims=[],
        timeout_sec=60.0,
        web_search_limit=6,
        web_fetch_limit=5,
        model_call_limit=8,
    )
    # d1 有材料，d2 无材料 → not all_covered；有 per-target HARD_STOP
    assert block.status == TASK_STATUS_BUDGET_EXHAUSTED
    assert block.research_meta.get("material_coverage", {}).get("directions", {}).get(
        "d1"
    ) is True
    assert block.research_meta.get("material_coverage", {}).get("directions", {}).get(
        "d2"
    ) is False


# ── Wrap-up 交付契约有限修复（离线构造；非 REAL_LLM 回放）──────────────


def test_wrapup_digest_includes_target_id_and_claim_id_fallback():
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "search_snippet",
            "title": "有 target",
            "url": "https://ex.com/a",
            "snippet": "线索非空文本",
        }
    )
    c.add(
        {
            "claim_id": "c3",
            "kind": "search_snippet",
            "title": "仅 claim_id",
            "url": "https://ex.com/b",
            "snippet": "另一条线索非空",
        }
    )
    c.add(
        {
            "kind": "search_snippet",
            "title": "无锚点",
            "url": "https://ex.com/c",
            "snippet": "第三线索非空",
        }
    )
    digest = _collector_digest_for_wrapup(c)
    assert "target=d1" in digest
    assert "target=c3" in digest
    assert "target=?" in digest
    # 锚点仅为模型提示，不改变卡是否算材料
    assert has_collected_material(c.by_claim("d1")) is True


def test_finish_output_contract_and_docstring_forbid_evidence_alias():
    contract = finish_output_contract_text()
    assert "sources" in contract
    assert "direction_id" in contract
    assert "page_excerpt" in contract and "search_snippet" in contract
    assert "evidence" in contract
    assert "忽略" in contract or "禁止" in contract
    wrap = wrapup_system_prompt()
    assert "禁止 search/fetch" in wrap or "禁止 search" in wrap
    assert "sources" in wrap
    assert contract in wrap

    tools = _build_tools(
        ResearchBudget(timeout_sec=30.0, valid_target_ids=("d1",)),
        EvidenceCollector(),
        finish_only=True,
    )
    # LangChain tool description 来自 docstring
    desc = tools[0].description or ""
    assert "sources" in desc
    assert "evidence" in desc
    assert "direction_id" in desc


def test_evidence_only_item_parsed_without_keeping_supported():
    """evidence/quote 不被解析；经真实降级后不得错误保留 supported。"""
    items, findings, _ = _split_submission(
        {
            "items": [
                {
                    "claim_id": "c1",
                    "claim": "某主张",
                    "status": "supported",
                    "conclusion": "应被降级",
                    "evidence": [
                        {
                            "source": "https://ja.wikipedia.org/wiki/x",
                            "type": "encyclopedia",
                            "quote": "看起来很长的摘录文字用于冒充证据。" * 3,
                        }
                    ],
                }
            ],
            "content_findings": [],
        }
    )
    assert findings == []
    assert len(items) == 1
    assert items[0].sources == []
    assert items[0].status != FACT_STATUS_SUPPORTED
    assert items[0].status == FACT_STATUS_UNVERIFIED


def test_empty_direction_id_finding_still_triggers_uncovered_placeholder_logic():
    """文档化现有行为：空 direction_id 不计入 covered_dirs（本轮不改补齐逻辑）。"""
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "finding": "有文本但无方向挂载的综述",
                    "support_status": "unverified",
                    "sources": [],
                }
            ],
        }
    )
    assert len(findings) == 1
    assert findings[0].direction_id == ""
    covered_dirs = {f.direction_id for f in findings if f.direction_id}
    assert covered_dirs == set()
    directions = [
        {"direction_id": "d1", "direction": "背景", "expected_value": "v"},
        {"direction_id": "d2", "direction": "作品", "expected_value": "v"},
    ]
    # 与 run_external_research 补齐逻辑一致（不改实现，仅断言集合语义）
    placeholders = []
    for d in directions:
        if d["direction_id"] not in covered_dirs:
            placeholders.append(d["direction_id"])
    assert placeholders == ["d1", "d2"]
    # 有材料 ≠ 已挂载 finding
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "wiki",
            "url": "https://ex.com/w",
            "snippet": "可读正文足够长用于材料覆盖判定。" * 4,
        }
    )
    assert has_collected_material(c.by_claim("d1")) is True
    assert "d1" not in covered_dirs


def test_correct_direction_id_and_sources_mounts_without_false_uncovered():
    body = "鹿乃は2010年に活動を開始した女性歌手である。" * 4
    c = EvidenceCollector()
    c.add(
        {
            "target_id": "d1",
            "kind": "page_excerpt",
            "title": "wiki",
            "url": "https://ex.com/kano",
            "snippet": body,
        }
    )
    _, findings, _ = _split_submission(
        {
            "items": [],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "direction": "背景",
                    "subject_label": "活动起点",
                    "finding": "2010 年开始活动",
                    "support_status": "partial",
                    "sources": [
                        {
                            "title": "wiki",
                            "url": "https://ex.com/kano",
                            "source_type": "media",
                            "relevant_excerpt": body[:120],
                            "kind": "page_excerpt",
                        }
                    ],
                },
                {
                    "direction_id": "d1",
                    "subject_label": "另一候选角度",
                    "finding": "同方向第二条独立 finding",
                    "support_status": "unverified",
                    "sources": [
                        {
                            "title": "线索",
                            "url": "https://ex.com/s",
                            "relevant_excerpt": "仅搜索级线索摘要文字。",
                            "kind": "search_snippet",
                        }
                    ],
                },
            ],
        },
        collector=c,
    )
    assert [f.direction_id for f in findings] == ["d1", "d1"]
    covered_dirs = {f.direction_id for f in findings if f.direction_id}
    assert "d1" in covered_dirs
    assert findings[0].sources and findings[0].sources[0].kind == "page_excerpt"
    assert findings[0].support_status in (
        FACT_STATUS_PARTIAL,
        FACT_STATUS_SUPPORTED,
        FACT_STATUS_UNVERIFIED,
    )


# ── Finish 原始提交观测（离线；非 REAL_LLM）────────────────────────────


def _finish_tool():
    b = ResearchBudget(timeout_sec=30.0, valid_target_ids=("d1", "c1"))
    c = EvidenceCollector()
    tools = _build_tools(b, c, finish_only=True)
    return tools[0], c


def test_finish_obs_long_json_uncut_sha256_matches():
    tool, c = _finish_tool()
    pad = "x" * 2500
    payload_obj = {
        "items": [],
        "content_findings": [
            {
                "direction_id": "d1",
                "finding": pad,
                "support_status": "unverified",
                "sources": [],
            }
        ],
    }
    raw = json.dumps(payload_obj, ensure_ascii=False)
    assert len(raw) > 400
    assert "OK" in tool.invoke({"results_json": raw})
    assert len(c.finish_attempts) == 1
    att = c.finish_attempts[0]
    assert att["status"] == "accepted"
    assert att["raw_captured"] is True
    assert att["raw_persisted"] is False
    assert att["redacted_audit_copy_persisted"] is False
    assert att["raw_char_len"] == len(raw)
    assert att["raw_sha256"] == hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert att["raw_sha256"] == _sha256_text(raw)
    assert "…" not in att["results_json_redacted"][-5:]
    assert len(att["results_json_redacted"]) >= len(raw) - 50
    mem_raw = c.finish_raw_by_index[0]
    assert mem_raw == raw


def test_finish_obs_redaction_keeps_keys_and_array_len():
    tool, c = _finish_tool()
    payload_obj = {
        "items": [
            {
                "claim_id": "c1",
                "status": "unverified",
                "conclusion": "n",
                "sources": [
                    {
                        "title": "t",
                        "url": "https://ex.com/x?access_token=secret123&ok=1",
                        "relevant_excerpt": "摘录足够长用于结构保留测试。" * 2,
                        "kind": "search_snippet",
                    }
                ],
            }
        ],
        "content_findings": [
            {
                "direction_id": "d1",
                "subject_label": "A",
                "finding": "f1",
                "support_status": "unverified",
                "sources": [],
            },
            {
                "direction_id": "d1",
                "subject_label": "B",
                "finding": "f2",
                "support_status": "unverified",
                "sources": [],
            },
        ],
    }
    raw = json.dumps(payload_obj, ensure_ascii=False)
    assert "OK" in tool.invoke({"results_json": raw})
    att = c.finish_attempts[0]
    assert att["redaction_status"] == "ok"
    red = json.loads(att["results_json_redacted"])
    assert set(red.keys()) == set(payload_obj.keys())
    assert len(red["content_findings"]) == 2
    assert len(red["items"]) == 1
    assert len(red["items"][0]["sources"]) == 1
    blob = att["results_json_redacted"]
    assert "secret123" not in blob
    assert "access_token" in blob


def test_finish_obs_raw_parsed_linked_by_attempt_index():
    tool, c = _finish_tool()
    raw = json.dumps(
        {
            "items": [
                {
                    "claim_id": "c1",
                    "status": "supported",
                    "evidence": [
                        {
                            "source": "https://ex.com/a",
                            "quote": "看起来很长的伪造摘录文字。" * 4,
                        }
                    ],
                }
            ],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "有方向",
                    "support_status": "unverified",
                    "sources": [],
                }
            ],
        },
        ensure_ascii=False,
    )
    assert "OK" in tool.invoke({"results_json": raw})
    att = c.finish_attempts[0]
    items, findings, _ = _split_submission(c.submission, collector=c)
    assert att["attempt_index"] == 0
    assert "evidence" in att["results_json_redacted"]
    assert items[0].sources == []
    assert items[0].status != FACT_STATUS_SUPPORTED
    assert findings[0].direction_id == "d1"
    meta: Dict[str, Any] = {}
    summary = {
        "attempt_index": att["attempt_index"],
        "items": [{"claim_id": items[0].claim_id, "source_count": 0}],
        "findings": [{"direction_id": "d1", "source_count": 0}],
    }
    obs = _mount_finish_observability(meta, c, parsed_summary=summary)
    assert obs["finish_parsed_summary"]["attempt_index"] == att["attempt_index"]
    assert obs["redacted_audit_copy_attached"] is True
    assert obs["redacted_audit_copy_persisted"] is False
    assert obs["attempts"][0]["redacted_audit_copy_persisted"] is False


def test_finish_obs_invalid_json_keeps_fingerprint_no_submission():
    tool, c = _finish_tool()
    raw = "{not-json::"
    msg = tool.invoke({"results_json": raw})
    assert "invalid JSON" in msg
    assert c.has_submission() is False
    assert len(c.finish_attempts) == 1
    att = c.finish_attempts[0]
    assert att["status"] == "invalid_json"
    assert att["accepted"] is False
    assert att["raw_char_len"] == len(raw)
    assert att["raw_sha256"] == hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert att["redaction_status"] == "text_only"


def test_finish_obs_duplicate_does_not_overwrite_first_accepted():
    tool, c = _finish_tool()
    first = json.dumps(
        {
            "items": [],
            "content_findings": [
                {"direction_id": "d1", "finding": "first", "sources": []}
            ],
        },
        ensure_ascii=False,
    )
    second = json.dumps(
        {
            "items": [],
            "content_findings": [
                {"direction_id": "d1", "finding": "second", "sources": []}
            ],
        },
        ensure_ascii=False,
    )
    assert "OK" in tool.invoke({"results_json": first})
    assert "already submitted" in tool.invoke({"results_json": second})
    assert len(c.finish_attempts) == 2
    assert c.finish_attempts[0]["status"] == "accepted"
    assert c.finish_attempts[1]["status"] == "duplicate_ignored"
    assert c.submission["content_findings"][0]["finding"] == "first"
    assert c.finish_raw_by_index[0] == first


def test_finish_obs_meta_attach_persisted_false_until_disk():
    tool, c = _finish_tool()
    raw = json.dumps(
        {"items": [], "content_findings": [{"direction_id": "d1", "finding": "x"}]},
        ensure_ascii=False,
    )
    tool.invoke({"results_json": raw})
    meta: Dict[str, Any] = {}
    obs = _mount_finish_observability(meta, c, parsed_summary=None)
    assert meta["finish_observability"] is obs
    assert obs["redacted_audit_copy_attached"] is True
    assert obs["redacted_audit_copy_persisted"] is False
    assert obs["raw_persisted"] is False
    assert all(a["redacted_audit_copy_persisted"] is False for a in obs["attempts"])


def test_finish_obs_does_not_change_business_parse_outcome():
    """观测记账不改变 submission 解析与业务字段语义。"""
    tool, c = _finish_tool()
    raw = json.dumps(
        {
            "items": [
                {
                    "claim_id": "c1",
                    "status": "partial",
                    "conclusion": "结",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://ex.com/p",
                            "relevant_excerpt": "足够长的搜索摘要文本用于 partial。",
                            "kind": "search_snippet",
                        }
                    ],
                }
            ],
            "content_findings": [
                {
                    "direction_id": "d1",
                    "finding": "发现",
                    "support_status": "partial",
                    "sources": [
                        {
                            "title": "t",
                            "url": "https://ex.com/p",
                            "relevant_excerpt": "足够长的搜索摘要文本用于 partial。",
                            "kind": "search_snippet",
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    tool.invoke({"results_json": raw})
    items, findings, advice = _split_submission(c.submission, collector=c)
    assert len(c.finish_attempts) == 1
    assert items[0].claim_id == "c1"
    assert items[0].status == FACT_STATUS_PARTIAL
    assert findings[0].direction_id == "d1"
    assert findings[0].support_status == FACT_STATUS_PARTIAL
    assert advice == ""
