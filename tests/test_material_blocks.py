"""材料分块隔离与预算裁剪测试。

核心断言：
1. 内容材料块与受众洞察块**物理分离**（靠函数签名，不靠字符串约定）。
2. 裁剪按**多因素**（主题相关 / 核心论点 / 重复度 / 来源覆盖），不是类别机械排序。
3. 裁剪后块尾有省略说明（不静默丢弃）。
4. 失败时**不回退**到 280 字符截断结果。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import (  # noqa: E402
    BodyClaim,
    BodyEvidence,
    BodyStructure,
    NoteBodyAnalysis,
)
from app.services.material_blocks import (  # noqa: E402
    AUDIENCE_BLOCK_HEADER,
    CONTENT_BLOCK_HEADER,
    STYLE_REFERENCE_BLOCK_HEADER,
    _format_claim_line,
    build_audience_insight_block,
    build_content_material_block,
    build_style_reference_block,
    merge_material_blocks,
    merge_strategy_insight_blocks,
)
from app.services.writing_ammo import NoteAmmo  # noqa: E402


def _analysis(
    note_id: str = "n1",
    claims: List[BodyClaim] = None,
    degraded: List[str] = None,
) -> NoteBodyAnalysis:
    return NoteBodyAnalysis(
        note_id=note_id,
        title="标题",
        body_chars=100,
        body_total_chars=100,
        claims=claims or [],
        degraded=degraded or [],
    )


def _claim(
    text: str,
    claim_type: str = "content",
    core: bool = False,
    excerpt: str = "原文片段",
) -> BodyClaim:
    return BodyClaim(
        claim_type=claim_type,
        text=text,
        evidence=[BodyEvidence(excerpt=excerpt, verified=True)],
        is_core_claim=core,
    )


def _ammo(audience=None, disputes=None, dislikes=None, quotes=None) -> NoteAmmo:
    return NoteAmmo(
        note_id="n1",
        title="标题",
        source_label="n1",
        audience_signals=audience or [],
        disputes=disputes or [],
        dislikes=dislikes or [],
        golden_quotes=quotes or [],
    )


# ── 可感原文主展示微创 ──────────────────────────────────────────────────────

def test_format_claim_promotes_lived_excerpt_over_jargon_summary():
    """同条 claim：术语归纳 + 可感原文 → 主展示为可感说法，归纳降为要点。"""
    claim = BodyClaim(
        claim_type="content",
        text="木地板凭借极低粗糙度反射冷光，形成路径引导；电视机外壳勾出高光边缘",
        evidence=[
            BodyEvidence(
                excerpt="主角脚下的木地板凭借极低的粗糙度（湿漉或打蜡的质感）",
                verified=True,
            ),
            BodyEvidence(
                excerpt="把走廊尽头那点微弱的冷光硬生生反射了上来，形成了唯一的路径引导",
                verified=True,
            ),
        ],
    )
    line = _format_claim_line(claim, note_id="n1")
    assert "可感说法「" in line
    assert "硬生生" in line
    assert "要点：" in line
    # 主展示不是把术语摘要放在 [内容] 后第一位
    assert line.index("硬生生") < line.index("要点：")


def test_format_claim_keeps_summary_when_no_better_lived_excerpt():
    """没有更可感原文时，保持归纳为主（避免无脑抬第一条原文）。"""
    claim = BodyClaim(
        claim_type="content",
        text="全程没有一句台词，压抑来自机制节奏",
        evidence=[
            BodyEvidence(excerpt="全程没有一句台词", verified=True),
        ],
    )
    line = _format_claim_line(claim, note_id="n1")
    assert line.startswith("[内容] 全程没有一句台词")
    assert "可感说法" not in line


# ── 隔离 ────────────────────────────────────────────────────────────────────

def test_content_block_has_no_comment_signals():
    """内容材料块不得包含评论信号词。"""
    an = _analysis(claims=[_claim("这是一条内容信息")])
    block = build_content_material_block([an], budget=2400)
    assert CONTENT_BLOCK_HEADER in block
    for forbidden in ("底下有人在意", "有人意见不合", "有人嫌弃", "评论里原话"):
        assert forbidden not in block


def test_audience_block_has_no_claims():
    """受众洞察块不得包含正文 claim。"""
    ammo = _ammo(audience=["讨论焦点：某个问题"])
    block = build_audience_insight_block([ammo], budget=1200)
    assert AUDIENCE_BLOCK_HEADER in block
    assert "内容材料" not in block
    assert "[内容]" not in block


def test_merge_keeps_two_distinct_headers():
    an = _analysis(claims=[_claim("内容信息")])
    ammo = _ammo(audience=["讨论焦点：x"])
    merged = merge_material_blocks(
        build_content_material_block([an], budget=2400),
        build_audience_insight_block([ammo], budget=1200),
    )
    assert CONTENT_BLOCK_HEADER in merged
    assert AUDIENCE_BLOCK_HEADER in merged
    # 两块标题各出现一次
    assert merged.count(CONTENT_BLOCK_HEADER) == 1
    assert merged.count(AUDIENCE_BLOCK_HEADER) == 1
    # Writer 合并不得夹带写法参考
    assert STYLE_REFERENCE_BLOCK_HEADER not in merged


def test_style_reference_skips_invalid_and_omits_expression_style():
    good = _analysis(note_id="n1")
    good.title = "光影法则"
    good.structure = BodyStructure(
        note_id="n1",
        opening_approach="编号清单切入",
        narrative_structure="原则→例证→方法",
        expression_style="术语密集的指导腔，不该出现在参考块",
        closing_approach="方法建议收束",
        content_type="explanation",
        structure_valid=True,
    )
    bad = _analysis(note_id="n2")
    bad.title = "无效结构"
    bad.structure = BodyStructure(
        note_id="n2",
        opening_approach="空话",
        narrative_structure="总分总",
        content_type="other",
        structure_valid=False,
    )
    block = build_style_reference_block([good, bad], budget=800)
    assert STYLE_REFERENCE_BLOCK_HEADER in block
    assert "explanation×1" in block
    assert "原则→例证→方法" in block
    assert "术语密集的指导腔" not in block
    assert "无效结构" not in block
    assert "禁止平权拼盘" in block or "禁止把不同 content_type" in block


def test_style_reference_empty_when_no_valid_structure():
    an = _analysis()
    an.structure = BodyStructure(structure_valid=False)
    block = build_style_reference_block([an], budget=800)
    assert "无可用写法参考" in block


def test_strategy_merge_order_content_style_audience():
    an = _analysis(claims=[_claim("内容信息")])
    ammo = _ammo(audience=["讨论焦点：x"])
    good = _analysis(note_id="n1")
    good.title = "评测文"
    good.structure = BodyStructure(
        note_id="n1",
        opening_approach="结论先行",
        narrative_structure="结论→论证→建议",
        content_type="review",
        structure_valid=True,
    )
    content = build_content_material_block([an], budget=2400)
    audience = build_audience_insight_block([ammo], budget=1200)
    style = build_style_reference_block([good], budget=800)
    merged = merge_strategy_insight_blocks(content, audience, style)
    assert merged.index(CONTENT_BLOCK_HEADER) < merged.index(STYLE_REFERENCE_BLOCK_HEADER)
    assert merged.index(STYLE_REFERENCE_BLOCK_HEADER) < merged.index(AUDIENCE_BLOCK_HEADER)


# ── 失败不静默 ──────────────────────────────────────────────────────────────

def test_empty_analyses_explicitly_states_no_material():
    """没有正文分析结果时必须显式说明，不能留空。"""
    block = build_content_material_block([], budget=2400)
    assert "没有获得正文语义分析结果" in block
    assert "不要据此认为正文已被完整阅读" in block


def test_failed_analysis_shows_degraded_reason():
    an = _analysis(degraded=["llm_fail"])
    block = build_content_material_block([an], budget=2400)
    assert "llm_fail" in block
    assert "不要据此认为正文已被完整阅读" in block


def test_soft_degradation_keeps_valid_claims():
    """软失败（部分 claim 被丢弃）不应作废整份分析。"""
    an = _analysis(
        claims=[_claim("一条有效内容")],
        degraded=["dropped_unverified_claims:2"],
    )
    block = build_content_material_block([an], budget=2400)
    assert "一条有效内容" in block
    assert "未获得正文内容材料" not in block
    # 但要披露丢弃数量
    assert "2 条内容因原文片段无法定位未被采纳" in block


def test_hard_degradation_discards_claims():
    """硬失败时即便有 claim 也不得进入材料块。"""
    an = _analysis(claims=[_claim("不该出现的内容")], degraded=["llm_fail"])
    block = build_content_material_block([an], budget=2400)
    assert "不该出现的内容" not in block
    assert "正文分析未成功完成" in block


def test_segmented_partial_fail_is_hard():
    """分段有失败 = 确有正文未进入分析 = 硬失败。"""
    an = _analysis(
        claims=[_claim("不该出现的内容")],
        degraded=["body_segmented_partial_fail:1"],
    )
    block = build_content_material_block([an], budget=2400)
    assert "不该出现的内容" not in block


def test_no_truncated_body_fallback():
    """失败时不得回退到 280 字符截断正文冒充完整处理。"""
    an = _analysis(degraded=["llm_fail"])
    block = build_content_material_block([an], budget=2400)
    assert "扫到的帖子" not in block
    assert "里头提到" not in block


# ── 事实边界 ────────────────────────────────────────────────────────────────

def test_content_block_marks_third_party_unverified():
    """块头保留第三方/未核实边界；说明不再命令「引用时保留性质」。"""
    an = _analysis(claims=[_claim("洛天依不侵权")])
    block = build_content_material_block([an], budget=2400)
    assert "不得当作官方事实" in block
    assert "未经核实不得当作定论" in block
    assert "第三方笔记" in block
    assert "引用时保留「第三方笔记」性质" not in block
    assert "不要写「材料/笔记/第三方」等来源标签" in block
    assert "默认直接表达" not in block


def test_audience_block_marks_not_fact_basis():
    ammo = _ammo(audience=["讨论焦点：x"])
    block = build_audience_insight_block([ammo], budget=1200)
    assert "不是内容事实依据" in block


# ── 多因素裁剪 ──────────────────────────────────────────────────────────────

def test_topic_relevance_beats_category_order():
    """主题相关的低类别 claim 必须排在高类别但无关的 claim 之前。

    这是「不能只按类别排序」的核心断言：
    低类别(推测)但与主题高度相关  vs  高类别(内容)但与主题无关。
    """
    relevant_speculation = _claim(
        "虚拟歌手的授权问题需要核实", claim_type="speculation", core=True
    )
    irrelevant_content = _claim(
        "无关的天气情况描述", claim_type="content", core=False
    )
    an = _analysis(claims=[irrelevant_content, relevant_speculation])
    block = build_content_material_block(
        [an], goal="虚拟歌手授权", topic="虚拟歌手", angle="", budget=2400
    )
    idx_rel = block.find("虚拟歌手的授权问题需要核实")
    idx_irr = block.find("无关的天气情况描述")
    assert idx_rel != -1 and idx_irr != -1
    assert idx_rel < idx_irr, "主题相关的推测应排在无关的内容之前"


def test_core_claim_kept_over_non_core():
    core = _claim("核心结论是作者不侵权", claim_type="opinion", core=True)
    peripheral = _claim("顺带一提的背景介绍文字", claim_type="content", core=False)
    an = _analysis(claims=[peripheral, core])
    block = build_content_material_block(
        [an], goal="不侵权", topic="侵权", angle="", budget=2400
    )
    assert block.find("核心结论是作者不侵权") < block.find("顺带一提的背景介绍文字")


def test_duplicated_claims_dropped_first():
    """重复表达的 claim 应被降权（只保留信息量最大的一条）。"""
    dup_a = _claim("作者认为这个游戏值得玩", claim_type="opinion")
    dup_b = _claim("作者认为这个游戏值得玩", claim_type="opinion")
    other = _claim("另一个完全不同的论点内容", claim_type="content", core=True)
    an = _analysis(claims=[dup_a, dup_b, other])
    block = build_content_material_block(
        [an], goal="值得玩", topic="游戏", angle="", budget=2400
    )
    assert block.count("作者认为这个游戏值得玩") == 1
    assert "另一个完全不同的论点内容" in block


def test_budget_trim_reports_dropped_count():
    """超预算时裁剪并在块尾说明省略数量（不静默丢弃）。"""
    claims = [_claim(f"第{i}条内容信息内容内容内容", claim_type="content") for i in range(60)]
    an = _analysis(claims=claims)
    block = build_content_material_block([an], goal="", topic="", angle="", budget=400)
    assert len(block) < len(
        "".join(f"  - 第{i}条内容信息内容内容内容" for i in range(60))
    )
    assert "因长度上限省略" in block
    assert "01b_writing_ammo.json" in block


def test_claims_without_evidence_not_in_block():
    """无证据的 claim 不进入材料块。"""
    an = _analysis(claims=[
        BodyClaim(claim_type="content", text="无证据的说法", evidence=[]),
    ])
    block = build_content_material_block([an], budget=2400)
    assert "无证据的说法" not in block


# ── 受众洞察按目标类型调整顺序 ──────────────────────────────────────────────

def test_audience_priority_varies_by_goal():
    ammo = _ammo(
        audience=["需求信号：想知道怎么玩"],
        disputes=["争议点：A 和 B 说法不同"],
        dislikes=["反感点：不喜欢硬吹"],
    )
    review = build_audience_insight_block(
        [ammo], goal="做个测评", topic="", angle="", budget=1200
    )
    tutorial = build_audience_insight_block(
        [ammo], goal="写个教程", topic="", angle="", budget=1200
    )
    assert review.find("争议点") < review.find("需求信号")
    assert tutorial.find("需求信号") < tutorial.find("争议点")
