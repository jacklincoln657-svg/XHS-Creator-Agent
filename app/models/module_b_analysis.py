"""账号表现分析结果模型（不写入 CreatorMemory）。"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, Field

from app.models.module_b_crosswork_contract import ClaimItem, ClaimPolarity

ClaimKind = Literal["fact", "observation", "hypothesis"]
AnalysisStatus = Literal["running", "completed", "failed", "partial", "blocked"]
# 分步真实状态：与整体 status 解耦
StepStatus = Literal[
    "completed", "skipped", "failed", "not_attempted", "blocked"
]

# --- 步骤集合定义（阶段 2 状态语义的核心）---
# 核心步骤：产出分析结论的必需环节。核心步骤失败/未完成 → partial 或 failed。
#   content_structure / reader_needs 是切片二实现的账号级综合能力，属核心。
CORE_STEPS = (
    "data_check",
    "single_note_comments",
    "content_structure",
    "reader_needs",
    "cross_work",
)
# 可选步骤：附加能力（如经验候选）。缺失不单独导致 partial。
OPTIONAL_STEPS = ("experience_candidates",)
# 阶段 2 后续预留步骤（切片三实现）：尚未实现时按 not_attempted 处理，
# 不得参与当前运行的整体状态推导（避免用未来步骤否定当前运行）。
RESERVED_STEPS = ()


def compute_run_status(
    step_status: Dict[str, str],
    *,
    core_steps: Sequence[str] = CORE_STEPS,
    optional_steps: Sequence[str] = OPTIONAL_STEPS,
    user_skipped: Sequence[str] = (),
    gate_blocked: Sequence[str] = (),
    has_results: bool = False,
    error: Optional[str] = None,
) -> str:
    """按核心/可选步骤推导整体状态。

    规则（经产品审查修正）：
    | 情况                                             | 整体状态  |
    |--------------------------------------------------|-----------|
    | 所有要求执行的核心步骤完成，可选能力缺失            | completed |
    | 核心分析部分完成，另一核心步骤失败或未完成          | partial   |
    | 核心分析因数据门禁无法启动                          | blocked   |
    | 执行过程整体发生错误且没有有效结果                  | failed    |
    | 用户主动跳过可选步骤                                | 不单独导致 partial |

    - `user_skipped` 中的步骤视为「用户主动不做」，不参与失败判定。
    - `gate_blocked` 中的步骤是被数据门禁拦下的核心步骤：
      若**没有任何核心步骤完成** → blocked（数据门禁拦截）；
      若已有核心步骤完成 → partial（如实反映跨作品综合未完成）。
    """
    skipped_by_user = set(user_skipped or ())
    gate_blocked_set = set(gate_blocked or ())
    core = [s for s in core_steps if s not in skipped_by_user]
    opt = [s for s in optional_steps if s not in skipped_by_user]

    core_states = [step_status.get(s, "not_attempted") for s in core]
    opt_states = [step_status.get(s, "not_attempted") for s in opt]

    # 核心步骤全部完成 → completed（可选能力缺失不影响）
    if core and all(s == "completed" for s in core_states):
        return "completed"

    # 核心步骤被门禁阻塞
    if any(s == "blocked" for s in core_states):
        return "blocked"
    gate_skipped = [
        s for s in core if s in gate_blocked_set
        and step_status.get(s, "not_attempted") == "skipped"
    ]
    if gate_skipped:
        # 只有在没有任何核心步骤完成时才算「数据门禁拦截」
        if not any(s == "completed" for s in core_states):
            return "blocked"
        return "partial"

    # 核心步骤有失败 → partial（若有部分结果）或 failed（若完全无结果）
    if any(s == "failed" for s in core_states):
        return "partial" if has_results else "failed"

    # 核心步骤未执行（not_attempted）→ partial 或 failed
    if any(s == "not_attempted" for s in core_states):
        return "partial" if has_results else "failed"

    # 核心步骤里有 skipped（非门禁原因，如诚实降级）→ 不算失败
    if any(s == "skipped" for s in core_states):
        return "partial" if has_results else "blocked"

    # 整体错误且无有效结果 → failed
    if error and not has_results:
        return "failed"

    return "completed"


class EvidenceRef(BaseModel):
    note_id: str
    kind: Literal["body", "comment"] = "comment"
    comment_id: Optional[str] = None
    excerpt: str = ""
    source: str = "opencli_comments"
    verified: bool = False  # 仅核验通过后为 True；未核验不得当真实证据
    # STAGE18C B 方案：由模型生成的证据标识（同一观察内唯一）。
    # 可空以兼容旧记录；**不得**由后处理重新生成或重新编号。
    evidence_id: Optional[str] = None


# --- 阶段 2 切片一新增模型（LLM 接线在切片二）---

# 评论信号类别（对应跨作品读者需求综合的 7 类）
CommentSignalType = Literal[
    "agreement",       # 共鸣与认可
    "question",        # 具体问题
    "unmet_need",      # 未满足需求
    "objection",       # 反对与质疑
    "correction",      # 补充与纠正
    "content_request", # 内容请求
    "low_value",       # 低价值反馈
]

# 内容类型（不固定标签体系：由 Agent 依正文归纳）
ContentType = Literal[
    "recommendation",  # 推荐
    "review",          # 测评
    "opinion",         # 观点
    "experience",      # 经验分享
    "discussion",      # 讨论
    "explanation",     # 讲解
    "list",            # 清单
    "story",           # 叙事
    "other",
]


class CommentSignal(BaseModel):
    """单条评论的信号分类。

    必须绑定真实评论原文；excerpt 需通过证据校验后才可进入跨作品结论。
    """

    signal_type: CommentSignalType = "low_value"
    excerpt: str = ""
    note_id: str = ""
    comment_id: Optional[str] = None
    # weak=仅情绪/弱信号；medium=明确表达；strong=具体且可操作
    signal_strength: Literal["weak", "medium", "strong"] = "weak"
    # 该信号是否已通过证据校验
    verified: bool = False
    note: str = ""


class WorkContentStructure(BaseModel):
    """单篇作品的内容结构分析（由正文归纳，非预设标签）。"""

    note_id: str = ""
    title: Optional[str] = None
    # 主体主题：作品主要讨论什么
    topic: str = ""
    # 细分主题：主体主题下的具体问题
    subtopic: str = ""
    # 内容类型
    content_type: ContentType = "other"
    content_type_note: str = ""
    # 作者核心观点
    core_viewpoint: str = ""
    # 开头切入方式
    opening_approach: str = ""
    # 论述/叙事结构
    narrative_structure: str = ""
    # 表达方式与语气
    expression_style: str = ""
    # 主要素材/案例
    materials_used: str = ""
    # 结尾与互动引导
    closing_approach: str = ""
    # 无法仅凭正文确定的内容（允许为空）
    uncertainties: List[str] = Field(default_factory=list)
    # 正文证据（必须通过证据校验）
    body_evidence: List[EvidenceRef] = Field(default_factory=list)
    # 是否已通过结构校验
    structure_valid: bool = False
    notes: str = ""


class LayeredClaim(BaseModel):
    kind: ClaimKind
    text: str
    note_ids: List[str] = Field(default_factory=list)
    evidence: List[EvidenceRef] = Field(default_factory=list)
    counter_evidence: List[EvidenceRef] = Field(default_factory=list)
    sample_limits: str = ""
    conclusion_boundary: str = ""


class SingleNoteCommentAnalysis(BaseModel):
    note_id: str
    title: Optional[str] = None
    status: Literal["success", "skipped", "failed"] = "success"
    skip_reason: Optional[str] = None
    comments_used: int = 0
    comments_fetched: int = 0
    truncated_hint: str = ""
    discussion_topic: str = ""
    agreement: str = ""
    disagreement: str = ""
    audience_dislikes: str = ""  # 对应 comment_analyzer.audience_dislikes，勿冒充提问
    questions: str = ""  # 未单独分析时保持空
    misunderstandings: str = ""
    form_feedback: str = ""  # 表达形式反馈未单独分析时保持空
    core_viewpoints_text: str = ""  # 评论干货观点，不作形式反馈
    claims: List[LayeredClaim] = Field(default_factory=list)
    raw_snapshot: Dict[str, Any] = Field(default_factory=dict)
    # 代表性评论样本（真实来源），不得自动当作某条 claim 的支持证据
    sample_comments: List[EvidenceRef] = Field(default_factory=list)
    # 评论信号分类（阶段 2 切片一新增模型；LLM 接线在切片二）
    comment_signals: List[CommentSignal] = Field(default_factory=list)
    # 本篇内容结构分析（阶段 2 切片一新增模型；LLM 接线在切片二）
    content_structure: Optional[WorkContentStructure] = None
    # 语义层执行备注（如某条链路失败）
    semantic_notes: str = ""
    evidence: List[EvidenceRef] = Field(
        default_factory=list,
        description="兼容旧字段；优先看 sample_comments / claims.evidence",
    )


class CrossWorkObservation(BaseModel):
    observation: str
    note_ids: List[str] = Field(default_factory=list)
    supporting_evidence: List[EvidenceRef] = Field(default_factory=list)
    counter_evidence: List[EvidenceRef] = Field(default_factory=list)
    sample_and_fetch_limits: str = ""
    conclusion_boundary: str = ""
    kind: ClaimKind = "observation"
    evidence_reject_notes: List[str] = Field(default_factory=list)
    unverifiable: bool = False
    # STAGE18C B 方案：原子子主张（显式声明，不依赖 extra='ignore'）。
    # 旧记录无此字段时为空列表 —— 旧数据行为明确，不被静默吞掉。
    claims: List[ClaimItem] = Field(default_factory=list)
    # STAGE18C B 方案：结构覆盖校验结论。
    #   claims_coverage_passed: claims 与 evidence 的**结构**覆盖是否完整
    #   claims_coverage_notes  : 5 类可追踪的失败原因
    # 注意：结构覆盖通过 **不等于** 论断被证据证明（无任何语义蕴含判断）。
    claims_coverage_passed: bool = True
    claims_coverage_notes: List[str] = Field(default_factory=list)


class ExperienceCandidate(BaseModel):
    candidate_id: str
    conclusion: str
    scope: str = ""
    supporting_evidence: List[EvidenceRef] = Field(default_factory=list)
    counter_evidence: List[EvidenceRef] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high", "unknown"] = "unknown"
    confidence_reason: str = ""
    data_limits: str = ""
    next_verification: str = ""
    status: Literal["pending_review"] = "pending_review"
    # 结构隔离：禁止 SYNTHETIC
    evidence_sources_allowed: List[str] = Field(
        default_factory=lambda: ["body", "comment"]
    )


class ReaderNeed(BaseModel):
    """跨作品读者需求（**需求**维度的核心产出）。

    关键约束：**support_count（评论条数）不能代替 work_coverage（作品数）**。
    一篇作品下 30 条类似评论 ≠ 30 篇作品都出现该需求。
    """

    need_id: str = ""
    description: str = ""
    # 所属主题（关联到内容结构的主题，便于按方向理解）
    topic: str = ""
    # 信号类别（7 类之一）
    signal_type: str = "question"
    # 支持该需求的已核验评论证据
    supporting_evidence: List[EvidenceRef] = Field(default_factory=list)
    # 有效评论条数（≠ 普遍程度）
    support_count: int = 0
    # 涉及作品数（普遍程度的真正度量）
    work_coverage: int = 0
    supporting_note_ids: List[str] = Field(default_factory=list)
    # 是否有跨作品重复（work_coverage >= 2）
    repeated_across_works: bool = False
    # --- 方向作用域（方向分层需求能力新增）---
    # direction=方向级需求（证据只落在 1 个内容方向内）
    # cross_direction=跨方向共同需求（证据跨 ≥2 个内容方向）
    # unassigned=方向未识别（无方向信息可归属）
    # 注意：level 由**证据的作品归属**程序判定，不采信 LLM 自述。
    level: Literal["direction", "cross_direction", "unassigned"] = "unassigned"
    direction_ids: List[str] = Field(default_factory=list)
    direction_names: List[str] = Field(default_factory=list)
    # 反面证据 / 相反观点（必须保留，不得丢弃）
    counter_evidence: List[EvidenceRef] = Field(default_factory=list)
    has_counter_evidence: bool = False
    # 置信程度与依据
    confidence: Literal["low", "medium", "high", "unknown"] = "unknown"
    confidence_reason: str = ""
    # 适用范围与限制
    scope: str = ""
    limitations: str = ""


class ContentDirection(BaseModel):
    """账号的一个内容方向（**方向**维度的核心产出）。"""

    direction_id: str = ""
    name: str = ""
    topic: str = ""
    subtopics: List[str] = Field(default_factory=list)
    content_types: List[str] = Field(default_factory=list)
    note_ids: List[str] = Field(default_factory=list)
    work_count: int = 0
    # 该方向下反复出现的表达/叙事结构
    narrative_patterns: List[str] = Field(default_factory=list)
    expression_traits: List[str] = Field(default_factory=list)
    body_evidence: List[EvidenceRef] = Field(default_factory=list)
    # 证据不足或不确定的部分
    uncertainties: List[str] = Field(default_factory=list)
    limitations: str = ""


class AccountSynthesis(BaseModel):
    """账号级综合报告（**综合**维度）。

    六个部分对应方案要求；缺数据的部分留空并标注，不编造。
    """

    # 1. 数据覆盖情况
    coverage: Dict[str, Any] = Field(default_factory=dict)
    # 2. 账号内容结构
    content_directions: List[ContentDirection] = Field(default_factory=list)
    # 3. 读者认可与共鸣
    resonance: List[ReaderNeed] = Field(default_factory=list)
    # 4. 反复出现的读者需求（方向分层：direction=方向级 / cross_direction=跨方向共同）
    repeated_needs: List[ReaderNeed] = Field(default_factory=list)
    # 4a. 方向级需求（只属于某一个内容方向）
    direction_needs: List[ReaderNeed] = Field(default_factory=list)
    # 4b. 跨方向共同需求（证据跨 ≥2 个内容方向）
    cross_direction_needs: List[ReaderNeed] = Field(default_factory=list)
    # 5. 争议与反例
    disputes: List[ReaderNeed] = Field(default_factory=list)
    # 6. 表现数据与分析局限
    performance_note: str = ""
    performance_state: str = "not_applicable"
    limitations: List[str] = Field(default_factory=list)
    # 整体说明
    summary: str = ""
    generated_at: str = ""
    # 方向分层说明：方向如何划分、需求如何归属（诚实标注，不确定项保留）
    direction_layer_note: str = ""
    # 垂直领域：用户未声明时为 unknown（本切片不做垂直领域自动分类）
    vertical_domain: str = "unknown"
    vertical_domain_state: Literal["declared", "unknown"] = "unknown"


class ModuleBAnalysisRun(BaseModel):
    analysis_id: str
    dataset_id: str
    account_role: str = ""
    display_label: str = ""
    status: AnalysisStatus = "running"
    created_at: str = ""
    updated_at: str = ""
    steps_executed: List[str] = Field(default_factory=list)
    steps_skipped: List[str] = Field(default_factory=list)
    # 分步真实状态（阶段 2 底座）：与整体 status 解耦
    step_status: Dict[str, str] = Field(default_factory=dict)
    # LLM 调用计数（复用机制可核查）
    llm_usage: Dict[str, int] = Field(default_factory=dict)
    # 核心/可选步骤说明（供报告层解释状态语义）
    core_steps: List[str] = Field(default_factory=list)
    optional_steps: List[str] = Field(default_factory=list)
    corpus_gate: Dict[str, Any] = Field(default_factory=dict)
    single_note: List[SingleNoteCommentAnalysis] = Field(default_factory=list)
    cross_work: List[CrossWorkObservation] = Field(default_factory=list)
    experience_candidates: List[ExperienceCandidate] = Field(default_factory=list)
    # 账号级综合报告（切片二新增）
    account_synthesis: Optional[AccountSynthesis] = None
    # ── STAGE12 可观测性（仅记录，不参与任何判定）────────────────────
    # 跨作品 LLM 的原始响应与解析结果快照。用于把"LLM 判断"与
    # "解析/校验后处理"彻底分开，使失败可归因。默认 None 兼容旧记录。
    cross_work_raw: Optional[Dict[str, Any]] = None
    # 跨作品 LLM 调用的元数据（模型/参数/耗时/usage/是否兜底）。
    # 取不到的字段一律记 "unavailable"，不猜测、不填 0。
    cross_work_call_meta: Optional[Dict[str, Any]] = None
    known_limits: List[str] = Field(default_factory=list)
    error: Optional[str] = None
    followup_policy: str = "仅允许基于本分析已有证据追问；不得自动二次爬取"
    # 由 Dataset 后端判定，禁止前端自行声明为真
    performance_comparison_available: bool = False
    analysis_capability_notes: List[str] = Field(default_factory=list)


class ModuleBAnalyzeRequest(BaseModel):
    dataset_id: str
    max_notes_to_analyze: int = Field(10, ge=1, le=10)
    max_comments_per_note_for_llm: int = Field(40, ge=5, le=80)
    run_cross_work: bool = True
    run_candidates: bool = True
    # 单篇语义分析（内容结构 + 评论信号）。切片二新增。
    # 关闭时只跑评论层分析，便于调试与纯回归测试。
    run_single_semantics: bool = True
