"""创作实验建议模型。

设计立场（经产品审查确认）
--------------------------
1. **实验是可验证的尝试，不是结论。**
   `hypothesis` / `change_plan` / `pass_condition` 是待验证的提议，
   与 Stage 2 的 `fact` / `observation` 分列，不得写成因果断言。

2. **方向作用域硬约束。**
   - `scope_level="direction"` → `direction_ids` **必须且只能有 1 个**方向。
   - `scope_level="account"` → 由跨方向共同需求生成，作用域为整个账号。
   二者不得互串（程序校验，不采信 LLM 自述）。

3. **正式数据与模拟数据分离。**
   `metric_state="synthetic_simulation"` 是**独立状态**，不得冒充
   `comparable`；模拟指标**不得**进入 `supporting_evidence`。

4. **口径纪律。**
   `ObservationMetric.caliber` 必须写清分子/分母/统计周期/来源；
   没有有效分母或统计周期不一致时，该指标标 `available=False`，
   不得把互动数量描述为「率 / 转化率」。

5. **实验结论只做人工记录。**
   `ExperimentExecution` 由创作者填写，系统不自动推断因果，
   不自动计算显著性。
"""

from __future__ import annotations

from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app.models.module_b_analysis import EvidenceRef

# 实验作用域：方向级（只服务一个内容方向）/ 账号级（跨方向共性）
ScopeLevel = Literal["direction", "account"]

# 观察指标种类：
# - content_signal：内容向信号（来自真实评论/正文的可数信号）
# - public_engagement：真实公开互动（点赞/评论/收藏…）
# - backend：创作者后台指标（真实 creator_backend 或模拟 synthetic）
MetricKind = Literal["content_signal", "public_engagement", "backend"]

# 指标分析状态：
# - content_only：只有内容向基线可用
# - public_baseline：只有真实公开互动可用（不等于后台口径）
# - comparable：真实后台指标口径/窗口/样本量均达标
# - insufficient：存在真实指标但样本/窗口/单位不达标
# - not_applicable：没有任何后台指标
# - blocked_by_synthetic：只有模拟指标（正式模式：不得产出表现向结论）
# - synthetic_simulation：模拟测试模式：允许用模拟基线做表现向分析
MetricState = Literal[
    "content_only",
    "public_baseline",
    "comparable",
    "insufficient",
    "not_applicable",
    "blocked_by_synthetic",
    "synthetic_simulation",
]

# 实验状态机：
#   proposed → accepted → in_progress → completed → evaluated
#   proposed → rejected（拒绝分支，rejected 与 evaluated 均为终态）
ExperimentStatus = Literal[
    "proposed",
    "accepted",
    "in_progress",
    "completed",
    "evaluated",
    "rejected",
]

# 实验结论（人工记录，非自动推断）
ExperimentConclusion = Literal[
    "effective",             # 有效
    "no_change",             # 无明显变化
    "ineffective",           # 无效
    "insufficient_evidence", # 证据不足
]


class MetricCaliber(BaseModel):
    """观察指标的计算口径。

    四要素缺一不可：分子、分母、统计周期、数据来源。
    任一缺失 → 该指标不可用（不得推测口径）。
    """

    numerator: str = ""
    denominator: str = ""
    stat_window: str = ""
    data_source: str = ""
    # 该指标是否为比率型（true 时必须同时有分子与分母）
    ratio: bool = False
    # 口径是否完整可用
    usable: bool = False
    # 不可用原因（如「无有效分母」「统计周期不一致」）
    unusable_reason: str = ""


class ObservationMetric(BaseModel):
    """一条可观察指标。"""

    metric_name: str = ""
    unit: str = ""
    kind: MetricKind = "content_signal"
    caliber: MetricCaliber = Field(default_factory=MetricCaliber)
    # 统计周期（用于比较时判断窗口是否一致）
    stat_window: str = ""
    # 统计周期是否与对照一致
    stat_window_aligned: bool = False
    # 基线值（同一口径下的历史基准）
    baseline_value: Optional[float] = None
    baseline_source: str = ""
    # 基线是否为模拟数据
    baseline_is_synthetic: bool = False
    # 与谁比、比什么、用哪个窗口
    comparison_rule: str = ""
    available: bool = False
    unavailable_reason: str = ""


class ObservedValue(BaseModel):
    """创作者人工记录的实际观察值。"""

    metric_name: str = ""
    value: Optional[float] = None
    unit: str = ""
    observed_at: str = ""
    source: str = ""
    # 观察值是否来自模拟数据
    is_synthetic: bool = False
    note: str = ""


class ExperimentExecution(BaseModel):
    """实验执行记录（人工填写，系统不自动推断因果）。"""

    # 创作者实际采用的内容调整
    adopted_change: str = ""
    # 对应的后续作品 ID
    followup_note_ids: List[str] = Field(default_factory=list)
    # 实际观察到的指标或内容信号
    observed_metrics: List[ObservedValue] = Field(default_factory=list)
    # 实验结论
    conclusion: Optional[ExperimentConclusion] = None
    conclusion_note: str = ""
    recorded_at: str = ""
    recorded_by: str = ""


class CreationExperiment(BaseModel):
    """一条创作实验建议。"""

    experiment_id: str = ""
    # 来源分析（可追溯回 Stage 2）
    analysis_id: str = ""
    dataset_id: str = ""
    account_role: str = ""
    # 来源账号（Stage 4 追加）：由 Dataset 写入，用于追溯 owner_account_key。
    # 注意：这不是身份验证依据 —— 账号身份必须经
    # Experiment → AnalysisRun → Dataset 追溯校验，不能只信本字段。
    account_user_id: str = ""
    title: str = ""

    # 作用域
    scope_level: ScopeLevel = "direction"
    direction_ids: List[str] = Field(default_factory=list)
    direction_names: List[str] = Field(default_factory=list)

    # 来源需求（合并后的需求簇，保留全部来源以供追溯）
    source_need_ids: List[str] = Field(default_factory=list)
    source_need_descriptions: List[str] = Field(default_factory=list)

    # 实验内容
    hypothesis: str = ""
    change_plan: str = ""
    observation_metrics: List[ObservationMetric] = Field(default_factory=list)
    pass_condition: str = ""
    fail_condition: str = ""

    # 证据
    supporting_evidence: List[EvidenceRef] = Field(default_factory=list)
    counter_evidence: List[EvidenceRef] = Field(default_factory=list)
    evidence_coverage: int = 0
    evidence_work_ids: List[str] = Field(default_factory=list)

    # 置信度（程序判定，不采信 LLM 自述）
    confidence: Literal["low", "medium", "high", "unknown"] = "unknown"
    confidence_reason: str = ""

    # 优先级（程序计算）
    priority_score: float = 0.0
    priority_reason: str = ""

    # 指标分析状态
    metric_state: MetricState = "content_only"
    metric_state_reason: str = ""

    # 状态机
    status: ExperimentStatus = "proposed"
    review_note: str = ""
    execution: Optional[ExperimentExecution] = None

    # 限制与声明
    limitations: List[str] = Field(default_factory=list)
    synthetic_notice: str = ""
    created_at: str = ""
    updated_at: str = ""


# --- 状态机定义 ---

# 合法流转表（终态无出边）
ALLOWED_TRANSITIONS: Dict[str, tuple] = {
    "proposed": ("accepted", "rejected"),
    "accepted": ("in_progress", "rejected"),
    "in_progress": ("completed", "rejected"),
    "completed": ("evaluated",),
    "evaluated": (),
    "rejected": (),
}

TERMINAL_STATUSES = ("evaluated", "rejected")


def can_transition(current: str, target: str) -> bool:
    """状态流转是否合法。"""
    return target in ALLOWED_TRANSITIONS.get(current, ())


__all__ = [
    "ALLOWED_TRANSITIONS",
    "TERMINAL_STATUSES",
    "CreationExperiment",
    "ExperimentConclusion",
    "ExperimentExecution",
    "ExperimentStatus",
    "MetricCaliber",
    "MetricKind",
    "MetricState",
    "ObservedValue",
    "ObservationMetric",
    "ScopeLevel",
    "can_transition",
]
