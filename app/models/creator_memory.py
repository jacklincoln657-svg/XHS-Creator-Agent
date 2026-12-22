"""创作经验库（CreatorMemory，账号级长期经验）模型。

设计立场（Stage 4 存储落点决策确认）
------------------------------------
1. **独立资产，不与既有机制混存。**
   - 不复用 `human_feedback_store`（那是任务级操作事件，不是创作经验）。
   - 不并入**未经核验的** `ExperienceCandidate`（其 `status` 只能 `pending_review`，
     且 `scope` 曾被硬编码为「非自有账号正式记忆」）。
     —— 但经验候选**经身份核验 / 证据核验 / 质量门槛**后，
     可作为 `source_kind="experience_candidate"` 的 **candidate** 进入本审核体系，
     仍须经人工审核才可晋升为正式经验。
   - 不并入 `CreatorReferenceProfile`（那是**外部**创作者账号档案）。
     本模型只承载**本人账号**经人工审核的创作经验。

2. **来源是多态的，不能只有读者需求。**
   `sources` 为列表，每条带 `source_kind`：
   `reader_need` / `experiment` / `performance_experiment` / `creator_confirmed`。
   来源种类与经验类型解耦，新增来源类型不需要改存储结构。

3. **实验结论 ≠ 已验证的客观规律。**
   `assertion_level` 三层：
     - `observation`：观察到的一次现象
     - `assessed`：人工评估后的判断（含反证与限制）
     - `established`：经多次**独立**复现的稳定规律
   一次人工点「有效」**只能**得到 `assessed`，不得直接 `established`。

4. **适用范围必须随经验一起留存。**
   `scope_level` / `direction_ids` / `scope_note` 三者共同界定
   「这条经验在什么范围内成立」，避免被当作通用规律。

5. **账号隔离是硬约束。**
   `owner_account_key` 恒为 `own_{account_user_id}`（真实自有账号）或
   `sim_{sim_creator_id}`（内部模拟身份），只允许由**可信 Dataset**
   追溯生成；demo / external_public / 无效 id 一律拒绝生成。
   记忆**不得**跨账号读取，也**不得**跨命名空间（own ↔ simulated）读取。

6. **反证必须保留。**
   `counter_evidence` 不得在流转中被删除。
"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from app.models.module_b_analysis import EvidenceRef
from app.models.module_b_experiment import ObservedValue

# 来源种类（多态；不限于读者需求）
MemorySourceKind = Literal[
    "reader_need",             # 读者需求派生
    "experiment",              # 内容向实验结论
    "performance_experiment",  # 表现向实验结论（未来，预留）
    "creator_confirmed",       # 创作者主动确认
    "experience_candidate",    # 模块 B 经验候选派生（经核验后进入审核体系）
]

# 经验生命周期状态
#   candidate    候选，未经人工复核（不可注入）
#   confirmed    已人工确认，带证据与适用范围（可注入）
#   provisional  曾确认但出现反证/超范围，降级（一版不注入）
#   retired      已停用（终态，不可注入）
#   rejected     已驳回（终态，不可注入）
MemoryStatus = Literal[
    "candidate",
    "confirmed",
    "provisional",
    "retired",
    "rejected",
]

# 断言强度（结论 ≠ 规律）
AssertionLevel = Literal[
    "observation",  # 观察到的一次现象
    "assessed",     # 人工评估后的判断
    "established",  # 多次独立复现的稳定规律
]

# 经验作用域：方向级（只服务一个内容方向）/ 账号级（整个账号）
MemoryScopeLevel = Literal["direction", "account"]

# 可注入 Writer 的状态与强度组合（一版规则）
INJECTABLE_STATUSES = ("confirmed",)
INJECTABLE_ASSERTION_LEVELS = ("assessed", "established")
# 管理页可见全部状态；注入只认上面的组合
ALL_STATUSES = ("candidate", "confirmed", "provisional", "retired", "rejected")


class MemorySource(BaseModel):
    """一条来源及其**最小快照**。

    快照的作用：即使原始分析记录被修改或清理，
    也能解释这条经验产生时的依据。
    快照**不复制**完整 Experiment / Analysis 对象 ——
    原始来源仍是权威，快照只保证可追溯。
    """

    source_kind: MemorySourceKind
    # 来源标识：need_id / experiment_id；creator_confirmed 可为空
    source_id: str = ""
    # 来源生成时间
    captured_at: str = ""
    # 来源标题或原始结论
    title: str = ""
    # 适用方向
    direction_ids: List[str] = Field(default_factory=list)
    direction_names: List[str] = Field(default_factory=list)
    # 实验评估结论（仅 experiment 类来源有值）
    experiment_conclusion: str = ""
    # 实验状态（仅 experiment 类来源有值）
    experiment_status: str = ""
    # 证据覆盖作品
    evidence_work_ids: List[str] = Field(default_factory=list)
    # 必要的证据引用（不复制全部原文，仅保留可核验的必要引用）
    evidence_refs: List[EvidenceRef] = Field(default_factory=list)
    # 本来源**独立**的后续作品（每个实验各自保存，不只在 Entry 层汇总）
    followup_note_ids: List[str] = Field(default_factory=list)
    # 指标状态（涉及表现指标时）
    metric_state: str = ""
    # 数据真实性标记：是否含模拟数据
    data_is_synthetic: bool = False
    note: str = ""


class CreatorMemoryEntry(BaseModel):
    """一条账号级长期经验。"""

    memory_id: str = ""

    # --- 身份与隔离（硬约束，不可由调用方直接声明） ---
    owner_account_key: str = ""   # own_{account_user_id} 或 sim_{sim_creator_id}
    account_user_id: str = ""     # 账号 id（可空，仅作记录）
    # 恒为 own 或 simulated；写入前程序校验（键前缀 ↔ 角色必须一致）
    account_role: str = "own"

    # --- 内容 ---
    conclusion: str = ""           # 一句话经验
    scope_note: str = ""          # 适用范围的人类可读描述

    # --- 适用范围 ---
    scope_level: MemoryScopeLevel = "account"
    direction_ids: List[str] = Field(default_factory=list)
    direction_names: List[str] = Field(default_factory=list)

    # --- 来源（多态，可多来源） ---
    sources: List[MemorySource] = Field(default_factory=list)

    # --- 证据与观察 ---
    evidence_refs: List[EvidenceRef] = Field(default_factory=list)
    counter_evidence: List[EvidenceRef] = Field(default_factory=list)
    observed_values: List[ObservedValue] = Field(default_factory=list)
    followup_note_ids: List[str] = Field(default_factory=list)

    # --- 状态与强度 ---
    status: MemoryStatus = "candidate"
    assertion_level: AssertionLevel = "observation"
    confidence: Literal["low", "medium", "high", "unknown"] = "unknown"
    confidence_reason: str = ""
    limitations: List[str] = Field(default_factory=list)

    # --- 审核 ---
    reviewed_by: str = ""
    reviewed_at: str = ""
    review_note: str = ""
    created_at: str = ""
    updated_at: str = ""
    # 创作者自述来源的判断依据（仅 creator_confirmed 来源有值）。
    # 必须明确记录创作者自己的理由，不得伪装成机器核验或实验验证结果。
    creator_rationale: str = ""
    # 来源类型标记：是否为创作者自述（未经实验/评论核验）
    is_creator_asserted: bool = False


class RelatedEntryHint(BaseModel):
    """一条「可能相关的已有经验」提示。

    设计立场：**只提示，不处置。**
    - 程序层只判定「可能相关」（适用范围重叠 + 结论主题相似）；
    - **不判定**关系性质（不判断 supersedes / conflicts / stale）；
    - **绝不自动** retire / weaken / reject 任何已有经验；
    - 是否保留 / 替换 / 标记旧经验失效，一律由人工在审核时决定。

    已知局限：字符级 Jaccard 存在前缀偏误（共享长前缀的不同主题会得分偏高）。
    适用范围重叠已作为必要条件，但同一方向内的不同主题仍可能误报 ——
    通过「只提示不自动处置」控制风险。
    """

    memory_id: str
    conclusion: str = ""
    # 旧经验当前状态
    status: str = ""
    scope_level: str = ""
    direction_ids: List[str] = Field(default_factory=list)
    # 本期恒为 "possible_overlap"；预留 "supersedes" / "conflicts" / "stale"
    relation: str = "possible_overlap"
    # 实测相似度（字符二元组 Jaccard），供人工判断参考
    similarity: float = 0.0
    # 触发了哪几条判定条件
    reason: str = ""
    # 增强信号：两条经验的证据作品是否有交集
    evidence_shared: bool = False


def is_injectable(entry: CreatorMemoryEntry) -> bool:
    """是否允许注入 Writer（下游复用）。

    Stage 4 第一版统一规则：
    - `confirmed` + `assessed` / `established` → 允许注入
    - `provisional` → **不注入**（只在管理页展示）
    - `candidate` / `rejected` / `retired` → 禁止注入
    """
    return (
        entry.status in INJECTABLE_STATUSES
        and entry.assertion_level in INJECTABLE_ASSERTION_LEVELS
    )


__all__ = [
    "MemorySourceKind",
    "MemoryStatus",
    "AssertionLevel",
    "MemoryScopeLevel",
    "MemorySource",
    "CreatorMemoryEntry",
    "RelatedEntryHint",
    "INJECTABLE_STATUSES",
    "INJECTABLE_ASSERTION_LEVELS",
    "ALL_STATUSES",
    "is_injectable",
]
