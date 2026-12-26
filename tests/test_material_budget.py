"""材料预算与旧常量兼容性测试。

关键约束：
- `MAX_PACK_CHARS` / `MAX_CONTENT_EXCERPT` / `MAX_NOTES` **保持不变**（旧逻辑不动）。
- 新版分块预算独立于旧上限，且按类别分配。
- Writer Prompt 最终长度必须可测量（不默认 1600 足够）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import (  # noqa: E402
    BodyClaim,
    BodyEvidence,
    NoteBodyAnalysis,
)
from app.services.material_blocks import (  # noqa: E402
    build_audience_insight_block,
    build_content_material_block,
)
from app.services.writing_ammo import (  # noqa: E402
    AUDIENCE_INSIGHT_BUDGET,
    CONTENT_MATERIAL_BUDGET,
    MAX_CONTENT_EXCERPT,
    MAX_NOTES,
    MAX_PACK_CHARS,
    NoteAmmo,
)


def test_legacy_constants_unchanged():
    """旧常量必须保持不变（避免破坏既有测试与调用方）。

    ⚠️ **S8 批次 4.5 · 修复一**：`MAX_NOTES` **数值仍为 3**（默认值保留），
    但**篇数截断职责已取消** —— 它不再用于限制 Writer 接收的笔记数量。
    ⇒ 「常量不变」≠「行为不变」：行为断言见
      `tests/test_s8_b45_ammo_no_note_cap.py`。
    """
    assert MAX_CONTENT_EXCERPT == 280
    assert MAX_NOTES == 3
    assert MAX_PACK_CHARS == 1600


def test_on_demand_analyze_budget_independent_of_notes():
    """⚠️ **S8 批次 4.5 · 修复一·A**：评论分析补跑上限与笔记篇数**解耦**。

    历史上 `MAX_ON_DEMAND_ANALYZE = MAX_NOTES`（= 3）——
    理由是「写作只用 max_notes 篇笔记」。
    取消篇数截断后该理由不成立 ⇒ 上限必须独立，取既有单一真源
    `sample_cards.COMMENT_ANALYZE_MAX`（= 20）。
    """
    from app.services.research.sample_cards import COMMENT_ANALYZE_MAX
    from app.services.writing_ammo import MAX_ON_DEMAND_ANALYZE

    assert MAX_ON_DEMAND_ANALYZE == COMMENT_ANALYZE_MAX
    assert MAX_ON_DEMAND_ANALYZE != MAX_NOTES  # 已解耦


def test_new_budgets_independent_of_legacy():
    """新材料预算独立于旧 1600 上限。"""
    assert CONTENT_MATERIAL_BUDGET == 2400
    assert AUDIENCE_INSIGHT_BUDGET == 1200
    assert CONTENT_MATERIAL_BUDGET + AUDIENCE_INSIGHT_BUDGET == 3600


def _claims(n: int) -> List[BodyClaim]:
    return [
        BodyClaim(
            claim_type="content",
            text=f"第{i}条内容信息内容内容内容内容内容内容内容内容内容",
            evidence=[BodyEvidence(excerpt=f"原文{i}", verified=True)],
        )
        for i in range(n)
    ]


def test_content_block_respects_budget():
    an = NoteBodyAnalysis(note_id="n1", title="t", claims=_claims(200))
    block = build_content_material_block(
        [an], goal="", topic="", angle="", budget=CONTENT_MATERIAL_BUDGET
    )
    # 块长不超过预算 + 尾部省略说明的少量余量
    assert len(block) <= CONTENT_MATERIAL_BUDGET + 200
    assert "因长度上限省略" in block


def test_content_block_small_budget_trims():
    an = NoteBodyAnalysis(note_id="n1", title="t", claims=_claims(50))
    block = build_content_material_block(
        [an], goal="", topic="", angle="", budget=500
    )
    assert len(block) < 1500
    assert "因长度上限省略" in block


def test_audience_block_respects_budget():
    ammo = NoteAmmo(
        note_id="n1",
        title="t",
        source_label="n1",
        audience_signals=[f"需求信号{i}内容内容内容" for i in range(100)],
        disputes=[f"争议{i}内容内容内容" for i in range(50)],
    )
    block = build_audience_insight_block(
        [ammo], goal="", topic="", angle="", budget=AUDIENCE_INSIGHT_BUDGET
    )
    assert len(block) <= AUDIENCE_INSIGHT_BUDGET + 200
    assert "因长度上限省略" in block


def test_material_blocks_fit_in_expected_prompt_budget():
    """两块合计应在 3600 字符预算内（Writer Prompt 总量据此推算）。"""
    an = NoteBodyAnalysis(note_id="n1", title="t", claims=_claims(300))
    ammo = NoteAmmo(
        note_id="n1",
        title="t",
        source_label="n1",
        audience_signals=[f"需求{i}" for i in range(100)],
    )
    content = build_content_material_block(
        [an], goal="", topic="", angle="", budget=CONTENT_MATERIAL_BUDGET
    )
    audience = build_audience_insight_block(
        [ammo], goal="", topic="", angle="", budget=AUDIENCE_INSIGHT_BUDGET
    )
    total = len(content) + len(audience)
    assert total <= CONTENT_MATERIAL_BUDGET + AUDIENCE_INSIGHT_BUDGET + 400
