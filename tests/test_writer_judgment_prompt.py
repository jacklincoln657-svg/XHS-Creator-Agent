"""回退至 233559（Step1 完成 / Step2 撤销）后的 Writer / Strategy Prompt 钉。

- 保留：经历真实性、事实边界、策略覆盖、Step1 自然结束等仍有效契约
- 反钉：仅确属 Step2 的措辞不得再出现（防止误回滚）
"""

from pathlib import Path

PROMPT = Path("app/prompts/content_generation_prompt.txt")
STRATEGY = Path("app/prompts/direct_expression_strategy_prompt.txt")


def _text() -> str:
    return PROMPT.read_text(encoding="utf-8")


def _strategy() -> str:
    return STRATEGY.read_text(encoding="utf-8")


# ── 仍有效：经历真实性 / 事实边界 / 既有契约 ───────────────────────────
def test_writer_prompt_keeps_existing_contracts():
    """既有契约不得被回退破坏。"""
    text = _text()
    assert "线索用法" in text
    assert "事实边界" in text
    assert "根据评论区反馈" in text
    assert "大家都说" in text
    assert "仅当策略允许或共鸣任务需要时：可用第一人称观点" in text
    assert "可直接发布" in text
    # 经历边界不得被削弱
    assert "禁止改写成「我上周/我去年/我亲自……」" in text
    assert "经历边界" in text
    assert "创作者提供的真实经历" in text


def test_writer_follows_strategy_block_when_present():
    """有表达策略块时，Writer 须以其为硬约束（Step1 前即存在）。"""
    text = _text()
    assert "【Direct 表达策略（成文必须遵守）】" in text
    assert "genre / stance / structure / first_person_policy" in text
    assert "严格按其中文体、立场、结构与第一人称策略写" in text
    assert "结构优先遵守表达策略块的 structure" in text


def test_strategy_prompt_keeps_step1_scope_and_natural_end():
    """Step1：证据范围规则 10–12 与自然结束口径保留；无规则 13。"""
    text = _strategy()
    assert "证据范围匹配" in text
    assert "不超过" in text and "证据范围" in text
    assert "不强制兜底结构" in text
    assert "允许自然结束" in text
    assert "自然结束指的是**不硬凑**，不是**不许收**" in text
    assert "该总结时照常总结" in text
    assert "{evidence_scope}" in text
    # Step2 规则 13 已撤销
    assert "措辞不得带出系统元表述" not in text
    assert "默认直接描述内容本身" not in text


# ── Step2 专属反钉（不得再出现）──────────────────────────────────────
def test_writer_prompt_does_not_contain_step2_four_judgments():
    text = _text()
    assert "写之前，先过这四个判断" not in text
    assert "这篇要解决读者的什么问题" not in text


def test_writer_prompt_does_not_contain_step2_stop_and_reader_fit():
    text = _text()
    assert "上限，不是配额" not in text
    assert "读者适配" not in text
    assert "术语多少本身不是目标" not in text


def test_writer_prompt_does_not_contain_step2_assertion_rules():
    """数字/动机断言与 Writer 侧「结论范围」条目属 Step2 扩写。"""
    text = _text()
    assert "数字断言" not in text
    assert "动机断言" not in text
    # 结论范围仍由约束块 / Strategy 规则 10 承担，不要求 Writer Prompt 再写一遍
    assert "多篇独立来源支撑" not in text


def test_writer_prompt_does_not_contain_step2_direct_expression_block():
    text = _text()
    assert "默认直接表达，不主动汇报取材过程" not in text
    assert "例外只有三类" not in text
    assert "省略来源 ≠ 可以把判断写成事实" not in text
    assert "必要信息目标" not in text


def test_constraint_block_matches_pre_step2_shape():
    """约束块：旧不确定标签；无表达口径；不 strip 第三方笔记。"""
    from app.models.expression_strategy import ExpressionStrategy
    from app.services.direct_expression_strategy import (
        format_strategy_constraint_block,
    )

    block = format_strategy_constraint_block(
        ExpressionStrategy(
            genre="观点",
            stance="观察者",
            core_axis_reasoning="唯一主轴是说明可核对的光影现象，不作第二承诺。",
            structure="据第三方笔记切入",
            first_person_policy="optional",
            reasoning={
                "task_goal": "g",
                "material_basis": ["第三方笔记称照明极其吝啬"],
                "audience_need": "n",
            },
            uncertainties=["素材来自第三方笔记，未经核实"],
        )
    )
    # ⚠️ **文案已更新（2026-12-03 对齐生产代码 `direct_expression_strategy.py:190`）**
    #    旧文案「不确定与限制（**成文必须遵守，不得违反**）」已替换为
    #    「不确定与限制（**内部执行纪律，成文必须遵守，但不要写进正文**）」
    #    ⇒ 语义**更强**（额外要求"不要写进正文"）⇒ 契约未被削弱。
    assert "不确定与限制（**内部执行纪律，成文必须遵守，但不要写进正文**）" in block
    assert "结论范围约束" in block
    assert "多篇独立来源" in block
    assert "表达口径" not in block
    assert "默认不先交代它来自哪篇笔记" not in block
    # 回退后不再清洗：原始措辞保留
    assert "第三方笔记" in block


def test_material_block_restored_to_pre_step2_header():
    from app.models.schemas import BodyClaim, BodyEvidence, NoteBodyAnalysis
    from app.services.material_blocks import (
        CONTENT_BLOCK_HEADER,
        build_content_material_block,
    )

    assert "第三方笔记" in CONTENT_BLOCK_HEADER
    an = NoteBodyAnalysis(
        note_id="n1",
        title="标题",
        body_chars=100,
        body_total_chars=100,
        claims=[
            BodyClaim(
                claim_type="content",
                text="照明极其吝啬",
                is_core_claim=True,
                evidence=[BodyEvidence(excerpt="原文片段", verified=True)],
            )
        ],
        degraded=[],
    )
    block = build_content_material_block([an], budget=2400)
    assert "引用时保留「第三方笔记」性质" not in block
    assert "不要写「材料/笔记/第三方」等来源标签" in block
    assert "默认直接表达" not in block
