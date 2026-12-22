"""自有账号受众报告的数据模型（M4）。

结构对应账号级报告的六个维度 + 单篇观察。
每条发现（``AudienceFinding``）必须带可回溯的依据。
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class AudienceFinding(BaseModel):
    """一条受众分析发现。

    ``evidence_refs`` 是评论编号（如 ``W1-3``），可在汇总文件中回溯原文。
    ``work_coverage``（涉及作品数）**由程序计算**，不从 LLM 采信。
    """

    text: str = Field(default="", description="这条发现的客观描述（一到两句）")
    evidence_refs: List[str] = Field(
        default_factory=list,
        description="支撑该发现的评论编号列表（如 ['W1-3', 'W2-7']）",
    )
    representative_quotes: List[str] = Field(
        default_factory=list,
        description="典型原文摘录，必须与材料中某条评论逐字一致",
    )
    work_coverage: int = Field(
        default=0,
        description="该发现涉及的作品数（程序计算，不采信 LLM 自述）",
    )
    coverage_note: str = Field(
        default="",
        description="覆盖说明，如「仅见于 W1（单篇结论）」",
    )


class PerNoteObservation(BaseModel):
    """单篇作品的评论区观察。"""

    work_ref: str = Field(default="", description="作品编号，如 'W3'")
    title: str = Field(default="", description="作品标题")
    observation: str = Field(default="", description="这篇评论区在讨论什么")
    distinctiveness: str = Field(
        default="", description="与其它作品相比的独特之处（可为空）"
    )


class CreationInsight(BaseModel):
    """一条创作启示（从评论反馈中提炼，必须对应证据）。"""

    suggestion: str = Field(
        default="", description="具体可执行的创作方向（不要空泛建议）"
    )
    evidence_refs: List[str] = Field(
        default_factory=list, description="支撑该方向的评论编号列表"
    )
    signal_strength: Literal["strong", "moderate", "weak"] = Field(
        default="weak",
        description="证据强弱：strong=多篇反复出现 / moderate=约2篇 / weak=单篇初步信号",
    )
    rationale: str = Field(
        default="", description="为什么从这些证据能推出这个方向（一到两句）"
    )
    work_coverage: int = Field(
        default=0, description="涉及的作品数（程序计算，不采信 LLM 自述）"
    )
    coverage_note: str = Field(
        default="", description="覆盖说明，如「仅见于 W1（单篇初步信号）」"
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "suggestion": self.suggestion,
            "evidence_refs": list(self.evidence_refs),
            "signal_strength": self.signal_strength,
            "rationale": self.rationale,
            "work_coverage": self.work_coverage,
            "coverage_note": self.coverage_note,
        }


class AudienceReport(BaseModel):
    """账号级受众反馈分析报告。"""

    # A. 受众整体画像
    overall_summary: str = Field(
        default="",
        description="开篇总述：本次评论样本中的受众大致是什么样的群体、主要关注什么",
    )
    # B. 账号现有内容的反馈特征
    content_feedback: str = Field(
        default="",
        description="账号现有内容吸引了什么样的反馈、不同作品之间呈现什么规律",
    )
    # C. 对后续内容创作的启示
    creation_insights: List[CreationInsight] = Field(default_factory=list)
    # D. 六个分析维度
    audience_profile: List[AudienceFinding] = Field(default_factory=list)
    # 2. 兴趣倾向
    interest_tendencies: List[AudienceFinding] = Field(default_factory=list)
    # 3. 共鸣点
    resonance_points: List[AudienceFinding] = Field(default_factory=list)
    # 4. 厌恶与反感
    dislike_points: List[AudienceFinding] = Field(default_factory=list)
    # 5. 潜在需求
    latent_demands: List[AudienceFinding] = Field(default_factory=list)
    # 6. 分析局限性
    limitations: List[str] = Field(default_factory=list)
    # 逐篇观察
    per_note_observations: List[PerNoteObservation] = Field(default_factory=list)

    # 元信息（程序填写，不来自 LLM）
    dataset_id: str = ""
    account_label: str = ""
    account_role: str = ""
    homepage_url: str = ""
    source_note: str = ""
    generated_at: str = ""
    analysis_scope: Dict[str, Any] = Field(default_factory=dict)
    known_limits: List[str] = Field(default_factory=list)
    cleanup: Dict[str, Any] = Field(default_factory=dict)
    identity_notice: str = Field(
        default="", description="账号归属声明（他人公开账号时必填）"
    )


# ---------------------------------------------------------------- LLM 输出契约


class _LLMOut(BaseModel):
    """LLM 的原始输出（不含程序计算字段）。"""

    overall_summary: str = Field(
        default="", description="受众整体画像：本次样本中的受众大致是什么样的群体、主要关注什么"
    )
    content_feedback: str = Field(
        default="", description="账号现有内容的反馈特征：不同作品之间呈现什么规律"
    )
    creation_insights: List[CreationInsight] = Field(default_factory=list)
    audience_profile: List[AudienceFinding] = Field(default_factory=list)
    interest_tendencies: List[AudienceFinding] = Field(default_factory=list)
    resonance_points: List[AudienceFinding] = Field(default_factory=list)
    dislike_points: List[AudienceFinding] = Field(default_factory=list)
    latent_demands: List[AudienceFinding] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)
    per_note_observations: List[PerNoteObservation] = Field(default_factory=list)


__all__ = [
    "AudienceFinding",
    "AudienceReport",
    "CreationInsight",
    "PerNoteObservation",
]
