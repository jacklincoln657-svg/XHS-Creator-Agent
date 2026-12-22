# -*- coding: utf-8 -*-
"""Direct 表达策略结构化结果（阶段二）。"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

GenreLiteral = Literal[
    "测评",
    "推荐",
    "分析",
    "信息整理",
    "经验分享",
    "观点",
    "教程",
    "避雷",
    "清单",
]
StanceLiteral = Literal["亲历者", "观察者", "分析者", "整理者"]
FirstPersonPolicy = Literal["required", "optional", "avoid"]


class StrategyReasoning(BaseModel):
    task_goal: str = ""
    material_basis: List[str] = Field(default_factory=list)
    audience_need: str = ""


class ExpressionStrategy(BaseModel):
    genre: GenreLiteral
    stance: StanceLiteral
    # 必须在 structure 之前输出：用显式主轴推导压制材料声量（Bucket C/D）。
    core_axis_reasoning: str = Field(
        ...,
        min_length=8,
        description=(
            "先根据创作目标/受众/材料与标题角度写出本文唯一主轴推导"
            "（文章真正要完成的表达是什么、标题钩子在其中的角色、为何不是第二主轴；"
            "标题动作词不自动等于读者行动承诺）；"
            "再写 structure。勿写成逐句正文。"
        ),
    )
    structure: str = Field(..., min_length=2)
    first_person_policy: FirstPersonPolicy
    reasoning: StrategyReasoning = Field(default_factory=StrategyReasoning)
    uncertainties: List[str] = Field(default_factory=list)


class ExpressionStrategyDecisionResult(BaseModel):
    """校验后的策略 + 运行元数据（供 trace / 降级标记）。"""

    strategy: ExpressionStrategy
    status: Literal["ok", "degraded"] = "ok"
    errors: List[str] = Field(default_factory=list)
    raw_response: str = ""
    attempts: int = 1
    model: str = ""
    elapsed_ms: int = 0
    degraded_reason: Optional[str] = None
