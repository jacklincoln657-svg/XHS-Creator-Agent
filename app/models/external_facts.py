# -*- coding: utf-8 -*-
"""
外部事实研究：数据模型。

两级结构（互不替代）：
  · EvidenceCard   —— 检索过程中的**传输结构**（工具输出如何规范传递）
  · ExternalFactBlock —— 最终研究结果的**业务结构**（主创作 Agent 如何消费）

状态语义严格分离：
  · ExternalFactItem.status  —— 这条事实主张被证据支持到什么程度
  · ExternalFactBlock.status —— 整个研究任务执行到什么状态

来源类型与状态**不绑定**：官方来源也可能只提供部分支持（partial）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

# ── 事实级状态 ──────────────────────────────────────────────────────────
FACT_STATUS_SUPPORTED = "supported"
FACT_STATUS_PARTIAL = "partial"
FACT_STATUS_CONTRADICTED = "contradicted"
FACT_STATUS_CONFLICTING = "conflicting"
FACT_STATUS_UNVERIFIED = "unverified"

FACT_STATUSES = (
    FACT_STATUS_SUPPORTED,
    FACT_STATUS_PARTIAL,
    FACT_STATUS_CONTRADICTED,
    FACT_STATUS_CONFLICTING,
    FACT_STATUS_UNVERIFIED,
)

# ── 任务级状态 ──────────────────────────────────────────────────────────
TASK_STATUS_COMPLETED = "completed"
TASK_STATUS_PARTIAL = "partial"
TASK_STATUS_BUDGET_EXHAUSTED = "budget_exhausted"
TASK_STATUS_FAILED = "failed"
TASK_STATUS_SKIPPED = "skipped"

TASK_STATUSES = (
    TASK_STATUS_COMPLETED,
    TASK_STATUS_PARTIAL,
    TASK_STATUS_BUDGET_EXHAUSTED,
    TASK_STATUS_FAILED,
    TASK_STATUS_SKIPPED,
)

# ── 来源类型 ────────────────────────────────────────────────────────────
SOURCE_TYPE_OFFICIAL = "official"
SOURCE_TYPE_AUTHORITY = "authority"
SOURCE_TYPE_MEDIA = "media"
SOURCE_TYPE_COMMUNITY = "community"
SOURCE_TYPE_USER = "user"
SOURCE_TYPE_UNKNOWN = "unknown"

SOURCE_TYPES = (
    SOURCE_TYPE_OFFICIAL,
    SOURCE_TYPE_AUTHORITY,
    SOURCE_TYPE_MEDIA,
    SOURCE_TYPE_COMMUNITY,
    SOURCE_TYPE_USER,
    SOURCE_TYPE_UNKNOWN,
)


class ExternalSource(BaseModel):
    """单条外部证据的来源记录（必须保留可追溯性）。"""

    title: str = ""
    url: str = ""
    site: str = ""
    source_type: str = Field(
        default=SOURCE_TYPE_UNKNOWN,
        description=(
            "来源类型：official/authority/media/community/user/unknown。"
            "**只是分类，不是可信标签**——官方来源也可能只支持 partial。"
        ),
    )
    published_at: Optional[str] = Field(
        default=None, description="网页发布时间（未知则 None；不等于事件时间，也不等于检索时间）"
    )
    checked_at: str = Field(default="", description="核验时间（ISO8601）")
    relevant_excerpt: str = Field(
        default="", description="与该主张直接相关的原文摘录（不是整页正文）"
    )
    kind: str = Field(
        default="search_snippet",
        description="证据来源形态：search_snippet（搜索摘要）| page_excerpt（抓取正文）",
    )


class ExternalFactItem(BaseModel):
    """一条被核验的事实主张及其结论。"""

    claim_id: str = Field(default="", description="本次研究内的核验目标标识")
    claim: str = Field(default="", description="待核验的事实主张（研究目标）")
    status: str = Field(
        default=FACT_STATUS_UNVERIFIED,
        description=(
            "事实级状态：supported/partial/contradicted/conflicting/unverified。"
            "找不到证据不等于事实为假，只标 unverified。"
        ),
    )
    conclusion: str = Field(default="", description="核验结论（自然语言）")
    sources: List[ExternalSource] = Field(default_factory=list)
    scope: str = Field(default="", description="适用范围（平台/地区/版本/业务范围等）")
    limitations: List[str] = Field(default_factory=list)
    conflicts: List[str] = Field(default_factory=list)


class ContentFinding(BaseModel):
    """内容研究方向的发现结果（两层：内容价值 + 证据元数据）。"""

    direction_id: str = Field(default="", description="对应 d1/d2/...；禁止自造第三类 id")
    direction: str = Field(default="", description="原内容研究方向文本")
    subject_label: str = Field(
        default="", description="可选：发现对象标签，如《Stella-rium》"
    )
    finding: str = Field(
        default="",
        description="具体发现（背景、定位、制作参与等）；须有来源支撑范围",
    )
    why_useful: str = Field(
        default="",
        description="为何适合本期创作目标 / 能支撑什么介绍角度",
    )
    usable_snippet: str = Field(
        default="",
        description=(
            "可选：可供主 Agent 改写的已确认表述草稿。"
            "只能整理来源已支撑信息，禁止无证据乐评或推荐断言。"
        ),
    )
    usage_hint: str = Field(
        default="", description="使用建议（可用什么、勿越界写什么）"
    )
    support_status: str = Field(
        default=FACT_STATUS_UNVERIFIED,
        description=(
            "证据层：supported/partial/conflicting/unverified。"
            "仅约束能否当确定事实用，不是稿件主题。"
        ),
    )
    sources: List[ExternalSource] = Field(
        default_factory=list,
        description="须能覆盖 finding 所断言事实范围；宜含 page_excerpt",
    )
    open_questions: List[str] = Field(
        default_factory=list,
        description="尚未完成的研究（如听感、受众评价）",
    )
    coverage_note: str = Field(default="", description="覆盖范围说明")


class ExternalFactBlock(BaseModel):
    """外部研究任务的最终交付物（核验 items + 内容 findings）。"""

    status: str = Field(
        default=TASK_STATUS_COMPLETED,
        description=(
            "任务级状态：completed/partial/budget_exhausted/failed/skipped。"
            "与单条事实的 status 无关。"
        ),
    )
    items: List[ExternalFactItem] = Field(default_factory=list)
    content_findings: List[ContentFinding] = Field(
        default_factory=list,
        description="内容研究方向的发现；阶段 2 起由 ReAct 产出",
    )
    research_advice: str = Field(
        default="",
        description="可选：整体组织建议（如多入口）；非 confirmed_angle",
    )
    research_meta: Dict[str, Any] = Field(
        default_factory=dict,
        description="过程留痕：查询、耗时、预算消耗、触发依据、错误、执行时间线",
    )
    triggered_by: str = Field(
        default="", description="触发本次研究的原因（规则命中项 / 缺口描述）"
    )
    budget_used: Dict[str, Any] = Field(
        default_factory=dict, description="预算使用情况：搜索/读取/模型调用次数与耗时"
    )


# ── 研究必要性判断（轻量 LLM，非 Agent）────────────────────────────────
DECISION_REQUIRED = "REQUIRED"
DECISION_USEFUL = "USEFUL"
DECISION_SKIP = "SKIP"
DECISION_VALUES = (DECISION_REQUIRED, DECISION_USEFUL, DECISION_SKIP)


class ResearchTarget(BaseModel):
    """Assessment 提出的单条**事实核验**目标（进入 ReAct 前由 Python 规范化 claim_id）。"""

    claim: str = Field(default="", description="待核验的具体事实主张")
    priority: str = Field(default="medium", description="high/medium")
    purpose: str = Field(default="", description="为何需要核验")


EXECUTION_STATUS_NOT_WIRED = "not_wired"
EXECUTION_STATUS_PENDING = "pending"
EXECUTION_STATUS_EXECUTED = "executed"
EXECUTION_STATUS_VALUES = (
    EXECUTION_STATUS_NOT_WIRED,
    EXECUTION_STATUS_PENDING,
    EXECUTION_STATUS_EXECUTED,
)


class ContentResearchDirection(BaseModel):
    """内容研究方向（阶段 2 起可进入 ReAct；非 claim）。"""

    direction: str = Field(default="", description="要探索的内容方向（非 claim）")
    purpose: str = Field(default="", description="与创作目标的关系")
    expected_value: str = Field(
        default="",
        description="预期能为文章提供的内容价值（知识/背景/案例等）",
    )
    priority: str = Field(default="medium", description="high/medium")
    execution_status: str = Field(
        default=EXECUTION_STATUS_PENDING,
        description="pending=待执行 / executed=已跑 ReAct / not_wired=历史兼容",
    )


class ResearchNeedAssessmentResult(BaseModel):
    """ResearchNeedAssessment 的结构化输出。"""

    decision: str = Field(
        default=DECISION_SKIP,
        description="REQUIRED / USEFUL / SKIP",
    )
    reason: str = Field(default="", description="简短判断理由")
    research_targets: List[ResearchTarget] = Field(
        default_factory=list,
        description="事实核验任务；可空（若 content_directions 非空）",
    )
    content_directions: List[ContentResearchDirection] = Field(
        default_factory=list,
        description="内容研究方向；缺省/历史 JSON 无此字段时视为 []",
    )
    evidence_gaps: List[str] = Field(
        default_factory=list, description="现有材料不足之处"
    )
    source_preferences: List[str] = Field(
        default_factory=list, description="建议来源类型（可选）"
    )
    ok: bool = Field(
        default=True,
        description="解析/调用是否成功；False 表示 assessment_failed",
    )
    error: str = Field(default="", description="失败时的错误摘要")


__all__ = [
    "ContentFinding",
    "ContentResearchDirection",
    "DECISION_REQUIRED",
    "DECISION_SKIP",
    "DECISION_USEFUL",
    "DECISION_VALUES",
    "EXECUTION_STATUS_EXECUTED",
    "EXECUTION_STATUS_NOT_WIRED",
    "EXECUTION_STATUS_PENDING",
    "EXECUTION_STATUS_VALUES",
    "ExternalFactBlock",
    "ExternalFactItem",
    "ExternalSource",
    "ResearchNeedAssessmentResult",
    "ResearchTarget",
    "FACT_STATUS_CONFLICTING",
    "FACT_STATUS_CONTRADICTED",
    "FACT_STATUS_PARTIAL",
    "FACT_STATUS_SUPPORTED",
    "FACT_STATUS_UNVERIFIED",
    "FACT_STATUSES",
    "SOURCE_TYPES",
    "SOURCE_TYPE_AUTHORITY",
    "SOURCE_TYPE_COMMUNITY",
    "SOURCE_TYPE_MEDIA",
    "SOURCE_TYPE_OFFICIAL",
    "SOURCE_TYPE_UNKNOWN",
    "SOURCE_TYPE_USER",
    "TASK_STATUS_BUDGET_EXHAUSTED",
    "TASK_STATUS_COMPLETED",
    "TASK_STATUS_FAILED",
    "TASK_STATUS_PARTIAL",
    "TASK_STATUS_SKIPPED",
    "TASK_STATUSES",
]
