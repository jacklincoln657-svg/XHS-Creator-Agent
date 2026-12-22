from pydantic import BaseModel, Field, model_validator
from typing import Any, Dict, List, Literal, Optional


class HealthResponse(BaseModel):
    status: str = "ok"
    app_name: str
    version: str


class NoteItem(BaseModel):
    title: str = Field(..., description="Note title")
    content: str = Field(..., description="Note content")
    likes: int = 0
    favorites: int = 0
    comments: int = 0
    tags: List[str] = []
    author: Optional[str] = None
    publish_time: Optional[str] = None
    url: Optional[str] = None
    content_type: Optional[str] = None
    keyword_used: Optional[str] = None


class AnalyzeRequest(BaseModel):
    items: List[NoteItem]


class ScoredNoteItem(NoteItem):
    viral_score: float


class TitleFeatureStats(BaseModel):
    average_title_length: float
    titles_with_numbers: int
    titles_with_recommendation_words: int
    titles_with_question_marks: int


class AnalyzeResponse(BaseModel):
    total_count: int
    top_notes: List[ScoredNoteItem]
    top_keywords: List[str]
    top_tags: List[str]
    title_feature_stats: TitleFeatureStats
    title_patterns: List[str]
    insight_points: List[str]
    summary: str


class TopicItem(BaseModel):
    title: str
    reason: str


class TopicGenerateRequest(BaseModel):
    summary: str
    top_keywords: List[str]
    top_tags: List[str]
    title_patterns: List[str]
    insight_points: List[str]
    audience: str = "大学生女性"
    count: int = 10
    # 可选：写作素材包文本（正文背景+受众评论信号）；空则走旧路径
    audience_insights: str = ""
    # 可选：用户确认的创作任务上下文（非空时优先于词频）
    task_context: str = ""
    # 任务级虚构授权；关则标题不得无依据「我亲测」系钩子
    allow_fictional_experience: bool = True


class TopicGenerateResponse(BaseModel):
    topics: List[TopicItem]


class ContentGenerateRequest(BaseModel):
    topic: str
    reason: str
    audience: str = "大学生女性"
    tone: str = "真实分享"
    count: int = 3
    # 可选：与当前选题相关的写作素材包；空则兼容旧调用
    audience_insights: str = ""
    # 可选：与选题一致的任务上下文；空则兼容旧调用
    task_context: str = ""
    # 可选：正文 Prompt 相对路径；None/空 = 全局默认。仅允许 app/prompts/ 下文件。
    prompt_template_path: Optional[str] = Field(
        None,
        description=(
            "可选正文 Prompt 路径（相对项目根，且须在 app/prompts/ 内）。"
            "缺省 None 读取 content_generation_prompt.txt。"
        ),
    )


class ContentItem(BaseModel):
    title: str
    body: str
    hashtags: List[str]
    cta: str
    image_suggestion: str
    content_type: str


class ContentGenerateResponse(BaseModel):
    contents: List[ContentItem]


MaterialSource = Literal["items", "demo_sample", "theme_only", "handoff"]


class AgentRunRequest(BaseModel):
    audience: str = "大学生女性"
    tone: str = "真实分享"
    topic_count: int = 3
    content_count_per_topic: int = 2
    items: Optional[List[NoteItem]] = None  # inject crawled notes directly
    # None = 旧客户端兼容：items is None → sample；items 非空 → 用 items；[] → 硬失败
    # 新前端必须显式传入，禁止再用 items=None 猜测意图
    material_source: Optional[MaterialSource] = Field(
        None,
        description=(
            "材料来源：items=必须非空笔记；demo_sample=内置样本；"
            "theme_only=无笔记主题直创（不加载 sample）。"
            "缺省 None 保持旧语义。"
        ),
    )
    # 可选：来自已确认 ResearchBrief；与 subject/task_goal 概念分离，勿混用
    research_subject: str = Field(
        "",
        description="研究主题（Brief.subject）；描述研究对象，不等于创作目标",
    )
    task_goal: str = Field(
        "",
        description=(
            "兼容任务说明（Brief.task_goal）；旧总线，可同时含创作与研究表述。"
            "有 creation_goal 时写稿主轴优先读 creation_goal，本字段不作自动换题依据。"
        ),
    )
    creation_goal: str = Field(
        "",
        description=(
            "可选。最终要为读者交付的创作内容/价值（Assisted 优先自 Handoff/Brief）。"
            "空则回退 task_goal 兼容路径；Direct 无此字段时保持原独立入口行为。"
        ),
    )
    research_request: str = Field(
        "",
        description=(
            "可选。用户主动提出的研究请求（意图层种子）。"
            "供外部研究 Assessment 优先消费；不等于 research_targets；可空。"
        ),
    )
    content_angle: str = Field(
        "",
        description=(
            "可选内容角度（Brief.content_angle）；服务于创作目标，"
            "不得单独将研究方法/核验过程升级为文章主题。"
        ),
    )
    account_id: Optional[str] = Field(
        None,
        description="可选账号档案 id（data/accounts/*.yaml）；空则兼容旧调用",
    )
    enable_content_opportunities: bool = Field(
        False,
        description=(
            "兼容旧 A/B：为 True 且未传 selected_opportunity_index 时，"
            "仍会现场分析并注入全部机会块。产品路径请用预览接口 + "
            "opportunity_preview_id / selected_opportunity_index。"
        ),
    )
    opportunity_preview_id: Optional[str] = Field(
        None,
        description="内容机会预览 id；与 selected_opportunity_index 联用，避免重复分析",
    )
    selected_opportunity_index: Optional[int] = Field(
        None,
        description="用户选中的机会下标（来自预览）；None 表示跳过机会推荐",
        ge=0,
    )
    skipped_opportunity: bool = Field(
        False,
        description="研究路径显式跳过机会推荐时为 True；用于人工反馈落盘，不影响 Direct",
    )
    human_feedback_note: str = Field(
        "",
        description="可选：选中/跳过/改稿时的人工理由；空则仅记录类型",
    )
    # 已确认机会快照（handoff → Writer）；有有效 title 时优先于 preview 落盘查找
    selected_opportunity_snapshot: Optional["OpportunityCandidate"] = Field(
        None,
        description=(
            "用户已确认的 OpportunityCandidate 快照。"
            "优先于 opportunity_preview_id/index；不重新预览、不改写方向。"
        ),
    )
    # S7：用户选定的**研究发现快照**（独立于 selected_opportunity_snapshot）。
    # ⚠️ 与机会快照**并存、互不覆盖** ——
    #    机会 = 写什么角度；研究发现 = 凭什么这么说。
    # ⚠️ 只含用户明确接受（accepted）的发现。
    # ⚠️ 缺省为 None ⇒ 不注入研究结论块，行为与改动前完全一致。
    research_findings_snapshot: Optional["ResearchFindingsSnapshot"] = Field(
        None,
        description=(
            "用户已确认采用的研究发现快照（结论 + 支持证据 + 反例 + 局限）。"
            "独立于 selected_opportunity_snapshot；两者并存。"
            "空/缺省时不注入研究结论块。"
        ),
    )
    # 阶段 6 A6-9：来自选题研究 handoff 的材料引用。
    # 与 selected_opportunity_snapshot 配套：研究交接时由 load_handoff 解析出
    # 具体材料（notes），并把用户选中的研究方向转成 OpportunityCandidate 快照。
    handoff_id: Optional[str] = Field(
        None,
        description=(
            "可选：选题研究 handoff id。为 True 时材料来自 handoff 解析结果，"
            "而非 demo_sample 采样。"
        ),
    )
    aligned_intent_context: str = Field(
        "",
        description="选题研讨收敛的意向块（Intent Pack 文本）；高优先级创作指令",
    )
    # --- CreatorMemory（Stage 4）：用户主动选择才注入 ---
    use_creator_memory: bool = Field(
        False,
        description=(
            "是否引用本人账号的 CreatorMemory 经验。"
            "默认 False：不开启则完全不读取、不注入。"
        ),
    )
    selected_memory_ids: Optional[List[str]] = Field(
        None,
        description=(
            "可选：用户明确指定的记忆 id 列表。"
            "为空时按账号 + 主题 + 方向筛选；非空时只加载所选记忆。"
        ),
    )
    current_direction_ids: Optional[List[str]] = Field(
        None,
        description=(
            "可选：当前内容方向 id 列表。方向级经验必须与之一致才注入；"
            "为空时方向级经验不注入。"
        ),
    )
    # --- CreatorReference（外部参考创作者档案 → Writer 创作指导）---
    creator_reference_profile_id: Optional[str] = Field(
        None,
        description=(
            "可选：用户明确选择的外部参考创作者档案 profile_id。"
            "空 → Writer 完全不读取、不注入任何参考档案创作指导。"
            "只影响创作方法（写法/组织），不作为事实来源。"
        ),
    )
    creator_reference_version: Optional[int] = Field(
        None,
        description=(
            "可选：参考档案版本；空则用该档案的最新版本。"
            "指定则严格按该版本注入，保证任务与档案版本一致。"
        ),
    )
    prompt_template_path: Optional[str] = Field(
        None,
        description=(
            "可选正文 Prompt 路径，透传至 generate_contents。"
            "缺省 None 保持全局默认；Direct 实验期可指向临时实验文件。"
        ),
    )
    # --- 创作核心接线（项目二对齐）：用户确认的硬约束 ---
    writing_constraints: str = Field(
        "",
        description=(
            "用户在选题研讨 / Handoff 阶段确认的**硬约束**（如『少写方法论清单；保留口语』）。"
            "与 opportunity_summary（选题背景）语义分离，不可合并成一个模糊文本字段。"
            "空则保持旧行为。"
        ),
    )
    # --- 创作核心接线（项目二对齐）：是否启用共享创作核心 ---
    enable_creation_core: bool = Field(
        False,
        description=(
            "是否在本次写作中启用共享创作核心（ExpressionStrategy → Writer → Critic）。"
            "缺省 False：保持旧行为（仅 Writer，不产策略与审稿）。"
            "正式路径（handoff 快照 / 已选机会 / aligned_intent）服务端会强制开启。"
        ),
    )
    # B2.3：仅 Assisted（开始创作→选题对齐）入口置 True；Direct / 旧通用调用保持 False
    assisted_entry: bool = Field(
        False,
        description=(
            "是否来自 Assisted 写稿入口（含 handoff）。"
            "True 时服务端要求已具备创作承诺（creation_goal 或确认方向）；"
            "不得仅用 task_goal 放行。Direct 不得置 True。"
        ),
    )
    # --- 任务级经历授权（与 Direct 同真值；缺省允许虚构、经历为空）---
    creator_experience: str = Field(
        "",
        description="创作者提供的真实经历；有则注入 Writer，并影响 Strategy 亲历校验。",
    )
    allow_fictional_experience: bool = Field(
        True,
        description=(
            "是否允许虚构第一人称亲历。默认 True；"
            "False 时 Strategy/标题/约束块须遵守无依据不亲测。"
        ),
    )


class OpportunityEvidenceItem(BaseModel):
    note_id: str = ""
    note_title: str = ""
    kind: str = "comment"
    text: str = ""


class OpportunityCandidate(BaseModel):
    index: int = 0
    title: str
    audience_need: str = ""
    novelty: str = ""
    limitations: str = ""
    claim_type: str = "interpretation"
    evidence_strength: str = "medium"
    evidence: List[OpportunityEvidenceItem] = Field(default_factory=list)


class ContentOpportunityPreviewRequest(BaseModel):
    items: List[NoteItem] = Field(default_factory=list)
    account_id: Optional[str] = None
    research_subject: str = ""
    task_goal: str = ""
    content_angle: str = ""
    # 第二阶段可选：用户对候选方向的反馈（空则与第一阶段行为兼容）
    user_feedback: str = Field(
        "",
        description="研究反馈文本；仅调整选题角度，不得当作新采集事实",
    )
    conversation_context: str = Field(
        "",
        description="近期研讨对话；有则机会提炼应顺应已讨论维度，勿盲目推翻",
    )


class HumanFeedbackCreateRequest(BaseModel):
    """人工反馈落盘（最小复盘闭环）；非自动学习。"""

    account_id: Optional[str] = None
    research_subject: str = ""
    content_angle: str = ""
    task_goal: str = ""
    feedback_type: Literal[
        "select_opportunity",
        "skip_opportunity",
        "reorganize",
        "revise_draft",
    ] = "reorganize"
    reason: str = Field("", description="用户原始理由或修改意见")
    preview_id: Optional[str] = None
    selected_opportunity_index: Optional[int] = None
    opportunity_title: Optional[str] = None
    session_id: Optional[str] = None


class HumanFeedbackRecord(BaseModel):
    feedback_id: str
    created_at: str
    account_id: Optional[str] = None
    research_subject: str = ""
    content_angle: str = ""
    task_goal: str = ""
    topic_blob: str = ""
    feedback_type: str = ""
    reason: str = ""
    preview_id: Optional[str] = None
    selected_opportunity_index: Optional[int] = None
    opportunity_title: Optional[str] = None
    session_id: Optional[str] = None


class HumanFeedbackCreateResponse(BaseModel):
    ok: bool = True
    record: HumanFeedbackRecord


class ContentOpportunityPreviewResponse(BaseModel):
    preview_id: str
    opportunities: List[OpportunityCandidate] = Field(default_factory=list)
    degraded: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)
    observed_facts: List[str] = Field(default_factory=list)
    account_id: Optional[str] = None
    account_loaded: bool = False
    message: str = ""
    user_feedback_applied: bool = Field(
        False,
        description="本轮预览是否携带并应用了非空 user_feedback",
    )


class AgentGeneratedTopicWithContents(BaseModel):
    topic: TopicItem
    contents: List[ContentItem]


class AgentRunResponse(BaseModel):
    analysis_summary: str
    top_keywords: List[str]
    top_tags: List[str]
    title_patterns: List[str]
    insight_points: List[str]
    results: List[AgentGeneratedTopicWithContents]
    audience_insights: str = ""
    # --- 创作核心接线（项目二对齐）：可选增量字段 ---
    # 旧调用方（MCP / generate.html）逐字段读取 results，不会受影响。
    strategy_trace: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "共享 ExpressionStrategy 的执行记录（含 status / 策略 / 约束块 / 输入快照）。"
            "未启用创作核心时为 None。"
        ),
    )
    critic_result: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "共享 Critic 的执行结果（含 status / review_status / draft_a / draft_b）。"
            "未启用创作核心或 Critic 失败时可能为 None。"
        ),
    )
    creation_core_status: Optional[Dict[str, str]] = Field(
        None,
        description=(
            "创作核心各环节执行状态："
            "strategy=generated|skipped|failed，critic=completed|skipped|failed。"
            "降级必须留痕，不得静默。"
        ),
    )


class SearchCrawlRequest(BaseModel):
    """
    检索请求。生产路径在真实爬取前经意图门禁：
    - user_query（+ 可选 clarification）→ analyze_intent → 仅 ready 可搜
    - research_brief（已确认）→ 校验 ready 后按其 search_keywords 检索
    - 仅 keywords：兼容旧前端，视为用户已给定检索词（本地合成 ready Brief，不调 LLM）
    """

    keywords: List[str] = Field(
        default_factory=list,
        description="搜索关键词；有 user_query/brief 时会被 Brief.search_keywords 覆盖",
    )
    topic_words: List[str] = Field(default_factory=list, description="话题词列表，正文/标题至少包含其中一个；为空则不过滤")
    min_comments: int = Field(0, ge=0, description="评论数最小值（>=）")
    min_likes: int = Field(0, ge=0, description="点赞数最小值（>=）")
    min_favorites: int = Field(0, ge=0, description="收藏数最小值（>=）")
    target_count: int = Field(20, ge=1, description="目标采集条数")
    content_type: str = "图文"
    # ── 采集预算档位（与 budget_tier 语义不同，不可混用）───────────────
    # quick  = 候选池 48 + 正文墙钟 300s（省 LLM 评估成本）
    # standard = 候选池 90 + 正文墙钟 400s（正文入库更完整）
    # ⚠️ 默认 standard ⇒ 所有旧调用方无需改代码即进入标准档。
    crawl_depth: Literal["quick", "standard"] = Field(
        "standard",
        description="采集预算档位：quick=候选池48/墙钟300s；standard=候选池90/墙钟400s",
    )
    # 阶段六 A6-11：下游打捞通道开关。
    # 开启后，在 v7 判 low 但互动量达标的候选中再做一次独立语义判断
    # （场景指向性 + 可追问线索），捞回有价值素材。
    # 该通道**不改动 v7 的任何结论**，主通道入选集合完全不变。
    enable_downstream_salvage: Optional[bool] = Field(
        None,
        description="下游打捞通道开关；None=默认开启，False=关闭",
    )
    # 检索预算档位：fast / standard / deep（控制搜索次数与详情读取量）
    budget_tier: str = Field("standard", description="检索预算档位：fast|standard|deep")
    # hybrid=Playwright 关键词搜索 + OpenCLI 详情/评论（推荐，因 opencli search 当前不可用）
    # opencli=全程 OpenCLI；playwright=全程 Playwright
    recall_backend: str = Field(
        "hybrid",
        description="数据源：hybrid|opencli|playwright",
    )
    # ── 意图接入（可选；不破坏旧 keywords-only 调用）────────────────────────
    user_query: Optional[str] = Field(
        None,
        description="自然语言任务描述；存在时走意图分析门禁",
    )
    clarification: Optional[str] = Field(
        None,
        description="用户对上一轮澄清问题的补充；与 user_query 一并送入意图分析",
    )
    conversation_context: Optional[str] = Field(
        None,
        description="可选：近期对话摘要，帮助意图分析记住本会话已确认内容（非强制）",
    )
    account_id: Optional[str] = Field(
        None,
        description="可选账号配置 id（data/accounts/）",
    )
    research_brief: Optional["ResearchBrief"] = Field(
        None,
        description="已确认的 Brief；提供则跳过 LLM，仍做 ready 校验",
    )
    # ── 模块 C：研究路径（服务端据此强制剥离创作参考档案）──────────────
    # ⚠️ 缺省 "creation" ⇒ 现有调用方**零改动**（指纹不变）。
    # ⚠️ "insight" ⇒ 服务端强制清空 `creator_reference_profile_id`
    #    （见 `app/services/research/research_path_guard.py`）。
    research_path: Literal["creation", "insight"] = Field(
        "creation",
        description="研究路径：creation=创作研究；insight=用户与内容洞察（禁挂创作参考档案）",
    )
    # 洞察评论预算覆盖；None = 用 Settings 默认。创作路径忽略。
    insight_first_collect: Optional[int] = Field(
        None, description="洞察：每篇初次采集条数；空则用配置默认",
    )
    insight_per_note_cap: Optional[int] = Field(
        None, description="洞察：单篇累计上限；空则用配置默认",
    )
    insight_global_cap: Optional[int] = Field(
        None, description="洞察：本轮全局上限；空则用配置默认",
    )
    creator_reference_profile_id: Optional[str] = Field(
        None,
        description="可选：已确认的账号创作参考 profile_id；只影响检索规划与排序。洞察路径下服务端强制忽略。",
    )
    creator_reference_version: Optional[int] = Field(
        None,
        description="可选：参考档案版本；空则用最新",
    )
    skip_intent_gate: bool = Field(
        False,
        description="仅内部探针/适配器使用；生产入口不得设为 true",
    )
    # --- CreatorMemory（Stage 4）：选题研究侧，用户主动开启才注入 ---
    use_creator_memory: bool = Field(
        False,
        description=(
            "是否引用本人账号的 CreatorMemory 经验（选题研究侧）。"
            "默认 False：不开启则完全不读取、不注入。"
        ),
    )
    selected_memory_ids: Optional[List[str]] = Field(
        None,
        description="可选：用户明确指定的记忆 id 列表；非空时只加载所选记忆。",
    )
    current_direction_ids: Optional[List[str]] = Field(
        None,
        description="可选：当前内容方向 id 列表；方向级经验必须与之一致才注入。",
    )

    @model_validator(mode="after")
    def _require_search_input(self) -> "SearchCrawlRequest":
        if self.skip_intent_gate:
            return self
        if self.research_brief is not None:
            return self
        if (self.user_query or "").strip():
            return self
        if any(str(k).strip() for k in (self.keywords or [])):
            return self
        raise ValueError(
            "请提供 user_query、research_brief 或非空 keywords 之一"
        )


LocalSiteNoteCard = NoteItem  # backward-compat alias


class SearchCrawlResponse(BaseModel):
    target_count: int
    count: int
    used_keywords: List[str]
    items: List[NoteItem]
    # P0 研究元数据（前端可忽略；内部验收用）
    research_status: Optional[str] = None
    research_message: Optional[str] = None
    evidence_level: Optional[str] = None
    recalled: int = 0
    preranked: int = 0
    deep_fetched: int = 0
    budget_used: Optional[dict] = None
    # 意图追溯（接入后填写；旧调用方忽略即可）
    research_brief: Optional["ResearchBrief"] = None
    effective_search_keywords: List[str] = Field(default_factory=list)
    # 写稿页可回读；旧结果缺省为 None
    account_id: Optional[str] = None


class IntentAnalyzeRequest(BaseModel):
    """仅做意图分析、不启动检索（澄清流程可测）。"""

    user_query: str = Field(..., min_length=1)
    clarification: Optional[str] = None
    conversation_context: Optional[str] = None
    account_id: Optional[str] = None


class IntentAnalyzeResponse(BaseModel):
    brief: "ResearchBrief"
    composed_query: str
    allows_retrieval: bool


class CrawlPreviewResponse(BaseModel):
    """POST /local-crawl/previews：分析通过后返回预览，不启动检索。"""

    preview_id: str
    status: str = "pending"
    scope_fingerprint: str
    composed_query: str = ""
    research_brief: "ResearchBrief"
    effective_keywords: List[str] = Field(default_factory=list)
    expires_at: Optional[str] = None
    message: str = "研究方向已生成，请确认后再开始检索"


class CrawlRunCreateRequest(BaseModel):
    """
    创建后台任务。
    - 工作台确认路径：preview_id + 当前表单范围字段（服务端算指纹校验，不再次意图分析）
    - 兼容路径：不传 preview_id 时，用 user_query/keywords 直建（会分析）
    """

    preview_id: Optional[str] = None
    scope_fingerprint: Optional[str] = None  # 可选；缺省时由服务端按表单字段计算
    # 表单范围（确认路径用于指纹；兼容路径用于直建）
    user_query: Optional[str] = None
    clarification: Optional[str] = None
    keywords: List[str] = Field(default_factory=list)
    topic_words: List[str] = Field(default_factory=list)
    min_comments: int = 0
    min_likes: int = 0
    min_favorites: int = 0
    target_count: int = 20
    budget_tier: str = "standard"
    recall_backend: str = "hybrid"
    # ── 采集预算档位（与 SearchCrawlRequest 同名同义）───────────────────
    # ⚠️ 必须一起参与 scope_fingerprint 重建，否则预览/确认的指纹不一致 ⇒ 400。
    crawl_depth: Literal["quick", "standard"] = Field(
        "standard",
        description="采集预算档位：quick=候选池48/墙钟300s；standard=候选池90/墙钟400s",
    )
    account_id: Optional[str] = None
    # ── 模块 C：研究路径（insight ⇒ 服务端强制剥离创作参考档案）─────────
    # ⚠️ 缺省 "creation" ⇒ 现有调用方**零改动**。
    research_path: Literal["creation", "insight"] = Field(
        "creation",
        description="研究路径：creation=创作研究；insight=用户与内容洞察（禁挂创作参考档案）",
    )
    creator_reference_profile_id: Optional[str] = None
    creator_reference_version: Optional[int] = None
    # --- CreatorMemory（Stage 4）：选题研究侧，用户主动开启才注入 ---
    use_creator_memory: bool = Field(
        False,
        description=(
            "是否引用本人账号的 CreatorMemory 经验（选题研究侧）。"
            "默认 False：不开启则完全不读取、不注入。"
        ),
    )
    selected_memory_ids: Optional[List[str]] = Field(
        None,
        description="可选：用户明确指定的记忆 id 列表；非空时只加载所选记忆。",
    )
    current_direction_ids: Optional[List[str]] = Field(
        None,
        description="可选：当前内容方向 id 列表；方向级经验必须与之一致才注入。",
    )

    @model_validator(mode="after")
    def _require_preview_or_search_input(self) -> "CrawlRunCreateRequest":
        if (self.preview_id or "").strip():
            return self
        if (self.user_query or "").strip():
            return self
        if any(str(k).strip() for k in (self.keywords or [])):
            return self
        raise ValueError("请提供 preview_id，或提供 user_query / keywords")


class CrawlRunProgress(BaseModel):
    recalled: int = 0
    preranked: int = 0
    deep_fetched: int = 0
    deep_accepted: int = 0
    comment_ok: int = 0
    comment_fail: int = 0
    note_ids: List[str] = Field(default_factory=list)
    # OpenCLI 阶段汇总（绝对值，非增量）；与 comment_ok 增量分离
    opencli_comment_ok: Optional[int] = None
    opencli_comment_fail: Optional[int] = None
    # 各阶段真实墙钟耗时（毫秒），由单调时钟测量
    stage_timings_ms: Optional[dict] = None


class CrawlRunCreateResponse(BaseModel):
    """POST /local-crawl/runs：尽快返回，不等待采集结束。"""

    run_id: str
    status: str
    stage: str
    research_brief: Optional["ResearchBrief"] = None
    effective_keywords: List[str] = Field(default_factory=list)
    message: str = "任务已创建，正在后台执行"


class CrawlRunStatusResponse(BaseModel):
    """GET /local-crawl/runs/{run_id}"""

    run_id: str
    status: str
    stage: str
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    updated_at: Optional[str] = None
    finished_at: Optional[str] = None
    research_brief: Optional["ResearchBrief"] = None
    effective_keywords: List[str] = Field(default_factory=list)
    progress: CrawlRunProgress = Field(default_factory=CrawlRunProgress)
    error: Optional[str] = None
    result_available: bool = False
    research_status: Optional[str] = None
    research_message: Optional[str] = None
    count: Optional[int] = None


# ── 图片生成 ──────────────────────────────────────────────────────────────────

class ImageGenerateRequest(BaseModel):
    content: ContentItem
    topic: TopicItem
    image_count: int = Field(1, ge=1, le=4, description="生成图片数量，1-4 张")


class ImageGenerateResponse(BaseModel):
    image_paths: List[str] = Field(..., description="本地图片绝对路径列表")


# ── XHS MCP 发布格式 ───────────────────────────────────────────────────────────

class XHSPublishPayload(BaseModel):
    """直接对应小红书 MCP 服务 POST /api/v1/publish 的请求体"""
    Title: str = Field(..., max_length=20, description="标题，最多 20 字")
    Content: str = Field(..., description="正文 + CTA")
    ImagePaths: List[str] = Field(..., min_length=1, description="本地图片路径，至少 1 张")
    Tags: List[str] = Field(default_factory=list, description="话题标签（不含 #），最多 10 个")
    IsOriginal: bool = True
    Visibility: str = Field("公开可见", description="公开可见 / 仅自己可见 / 仅互关好友可见")


class XHSMCPToolArgs(BaseModel):
    """
    对应 xiaohongshu-mcp publish_content 工具的参数（MCP 协议层，字段名全小写）。
    与 XHSPublishPayload（REST API 层，PascalCase）区分使用。
    """
    title: str = Field(..., max_length=20, description="标题，最多 20 字")
    content: str = Field(..., description="正文 + CTA")
    images: List[str] = Field(..., min_length=1, description="本地图片路径，至少 1 张")
    tags: List[str] = Field(default_factory=list, description="话题标签（不含 #），最多 10 个")
    is_original: bool = True
    visibility: str = Field("公开可见", description="公开可见 / 仅自己可见 / 仅互关好友可见")
    schedule_at: Optional[str] = Field(None, description="定时发布 ISO8601，如 2025-01-01T10:00:00")
    products: List[str] = Field(default_factory=list, description="商品关键词")


class PreparePublishRequest(BaseModel):
    content: ContentItem
    topic: TopicItem
    image_count: int = Field(1, ge=1, le=4)
    is_original: bool = True
    visibility: str = "公开可见"
    mode: str = Field("mcp", description="调用模式：mcp（MCP 协议）或 rest（HTTP REST API）")


class PreparePublishResponse(BaseModel):
    rest_payload: XHSPublishPayload
    mcp_args: XHSMCPToolArgs
    image_paths: List[str]


class SendPublishRequest(BaseModel):
    payload: XHSPublishPayload
    mode: str = Field("mcp", description="调用模式：mcp 或 rest")


class SaveDraftRequest(BaseModel):
    """把 prepare 得到的完整成品写入小红书草稿箱（OpenCLI，不正式发布）"""
    mcp_args: XHSMCPToolArgs


class SendPublishResponse(BaseModel):
    success: bool
    message: str
    mode: str = "mcp"
    data: Optional[dict] = None


class AgentPublishRequest(BaseModel):
    """直接把 /agent/run 的完整输出传进来，指定要发布哪条内容"""
    agent_result: AgentRunResponse
    result_index: int = Field(0, description="选第几个话题，从 0 开始")
    content_index: int = Field(0, description="选第几条内容，从 0 开始")
    image_count: int = Field(1, ge=1, le=4)
    is_original: bool = True
    visibility: str = "公开可见"
    mode: str = "mcp"


# ── 飞书同步 ──────────────────────────────────────────────────────────────────

class FeishuSyncRequest(BaseModel):
    """把已生成的内容（对齐 MCP 参数）同步到飞书多维表格，与发布流程完全独立"""
    mcp_args: XHSMCPToolArgs
    content_type: str = Field("", description="内容类型（测评/清单/教程/避雷/分享）")


class FeishuSyncFromAgentRequest(BaseModel):
    """直接把 /agent/run 结果 + 图片路径传入，同步到飞书"""
    agent_result: AgentRunResponse
    result_index: int = Field(0, description="选第几个话题，从 0 开始")
    content_index: int = Field(0, description="选第几条内容，从 0 开始")
    image_paths: List[str] = Field(..., description="已生成的本地图片路径列表")
    is_original: bool = True
    visibility: str = "公开可见"


class FeishuSyncResponse(BaseModel):
    success: bool
    message: str


class FeishuCrawledSyncRequest(BaseModel):
    items: List[NoteItem]


# ── 评论区旁路分析（无状态情报快照，只观察不做创作决策）──────────────────────

class CommentAnalysisSnapshot(BaseModel):
    """单篇笔记评论区的客观情报快照；不含原始长评论，不含对下游的语气/策略指令。"""

    discussion_topic: str = Field(
        ...,
        description="结合原帖标题，一句话客观概括评论区实际围观或讨论的核心事件",
    )
    consensus: str = Field(
        ...,
        description="评论区达成的基本共识；无则填「无有效信息」",
    )
    controversy: str = Field(
        ...,
        description="主要分歧阵营（只描述各方看法，不站队）；无则填「无有效信息」",
    )
    audience_dislikes: str = Field(
        ...,
        description="受众雷点或反感点；无则填「无有效信息」",
    )
    core_viewpoints: List[str] = Field(
        default_factory=list,
        description="排除情绪发泄后，用户贡献的 2-3 条补充经验或干货；无营养时可为含「无有效信息」的单元素列表",
    )
    sentiment_trend: str = Field(
        ...,
        description="仅描述氛围与情绪倾向（如焦虑求助、愤怒吐槽、友好探讨）；禁止任何创作建议措辞",
    )
    golden_quotes: List[str] = Field(
        default_factory=list,
        description=(
            "1-2 句最具网感的评论原话（去 ID）；无则空列表。"
            "必须与某一条完整评论逐字完全一致；截短片段与原文不存在的句子会被丢弃。"
        ),
    )
    golden_quote_sources: List[int] = Field(
        default_factory=list,
        description=(
            "golden_quotes 各条对应的**原始评论列表下标**（source_index）。"
            "与 golden_quotes 一一对应、同序。"
            "注意：采集层未保留真实评论 ID，这里是位置索引，不是真实 ID。"
            "未通过逐字校验的引文不会出现在 golden_quotes 中，因此两份长度一致。"
        ),
    )
    golden_quote_rejects: Dict[str, int] = Field(
        default_factory=dict,
        description=(
            "引文校验拒绝统计（substring=截短冒充完整原话，absent=原文不存在，"
            "ambiguous=定位歧义，empty=空串，too_long=超长）。用于排查，不参与创作。"
        ),
    )
    consensus_claims: List[Dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "可验证的共识判断。每项含 text 与 source_indices（原始评论列表下标）。"
            "count/ratio 由程序按 source_indices 计算，不由 LLM 提供；"
            "越界下标会被剔除。用于给 consensus 中的群体程度判断提供可核对依据。"
        ),
    )
    consensus_violations: List[Dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "共识量词的降级记录（原文句、降级后句子、所需比例、实际支撑比例）。"
            "用于审计与排查，不参与创作。"
        ),
    )


# ── 情报胶囊 NoteBundle（一帖一 JSON 落盘；旁路沉淀，不改写稿主链路）──────────

class NoteMetaMetrics(BaseModel):
    likes: int = 0
    collects: int = 0
    comments: int = 0


class NoteBundle(BaseModel):
    """
    单篇笔记「全家福」：原文弹药 + 评论原料 +（可选）评论观察快照。
    落盘路径约定：data/raw/notes/{note_id}.json
    """

    note_id: str
    title: str = ""
    url: Optional[str] = None
    author: Optional[str] = None
    keyword_used: Optional[str] = None
    meta_metrics: NoteMetaMetrics = Field(default_factory=NoteMetaMetrics)
    raw_content: str = Field(
        "",
        description="完整正文（轻量去 HTML）；不传给评论旁路 LLM",
    )
    comments_raw: List[str] = Field(
        default_factory=list,
        description="高赞评论文本列表（建议 ≤50）",
    )
    comment_snapshot: Optional[CommentAnalysisSnapshot] = Field(
        None,
        description="评论旁路观察结果；未分析时为 null",
    )
    body_analysis: Optional["NoteBodyAnalysis"] = Field(
        None,
        description="正文语义分析结果（第三方笔记）；未分析时为 null",
    )
    metrics_known: Optional[bool] = Field(
        None,
        description=(
            "meta_metrics 三项互动数据是否均有可信来源。"
            "None=历史 Bundle，未标注（保持旧行为）；"
            "True=点赞/收藏/评论均有可信真实数据；"
            "False=互动数据未知或不完整（三项均应视为 unknown，不得当作真实 0）"
        ),
    )
    fetched_at: Optional[str] = None


# ── 第三方笔记正文语义分析（第一阶段）─────────────────────────────────────────

class BodyEvidence(BaseModel):
    """正文原文片段证据。

    **语义边界（重要）**：
    `verified=True` **仅表示**「该片段能在本篇 raw_content 中唯一定位」，
    **不表示**上层归纳结论正确，**也不表示**该内容属实。

    本阶段**不做**语义支持判定，因此不存在「支持 / 不支持」的布尔字段；
    语义评估状态由 `BodyClaim.support_status` 记录为 `unassessed`。
    """

    excerpt: str = Field(
        "",
        description="原文连续片段；归一化后须能在 raw_content 中唯一定位",
    )
    source: Literal["note_body"] = Field(
        "note_body",
        description="证据来源；正文分析只允许 note_body（评论不得混入）",
    )
    verified: bool = Field(
        False,
        description="仅表示原文定位成功/失败；不代表结论正确或内容属实",
    )


BodyClaimType = Literal[
    "content",      # 内容信息 / 案例 / 具体描述
    "opinion",      # 作者观点、判断、解释
    "experience",   # 作者自身经历与感受
    "speculation",  # 推测、传闻、未经核实
]

# ── 降级标记分级 ────────────────────────────────────────────────────────────
# 硬失败：本次分析未产出可用结果（内容材料块必须显式说明失败，不能留空）
BODY_DEGRADED_HARD = (
    "no_body",
    "llm_fail",
    "json_parse_fail",
    "no_verified_evidence",
    "body_segmented_partial_fail",
)
# 软失败：部分内容被丢弃，但已有结果可用（保留结果 + 注明丢弃数）
BODY_DEGRADED_SOFT_PREFIXES = ("dropped_unverified_claims", "body_segmented")


def is_hard_degraded(degraded: "List[str] | None") -> bool:
    """判断降级标记中是否含**硬失败**。

    硬失败 → 本次分析没有可靠结果，内容材料块必须显式写明失败原因。
    软失败 → 部分内容被丢弃，但剩余结果可用（继续使用并注明丢弃数）。
    """
    for d in degraded or []:
        d = str(d)
        if d in BODY_DEGRADED_HARD:
            return True
        if d.startswith("body_segmented_partial_fail"):
            return True
    return False


class BodyClaim(BaseModel):
    """从第三方笔记正文中提取的一条信息。

    边界：这是**带来源的第三方内容材料**，不是官方事实。
    `verification` 恒为 `third_party_unverified`，除非后续阶段接入官方核查。
    """

    claim_type: BodyClaimType = Field(
        "content",
        description="内容信息 / 作者观点 / 个人体验 / 推测传闻",
    )
    text: str = Field(
        "",
        description="归纳后的判断（≤200 字）",
    )
    evidence: List[BodyEvidence] = Field(
        default_factory=list,
        description="支撑该判断的原文片段；定位失败的片段不会进入此列表",
    )
    verification: Literal["third_party_unverified"] = Field(
        "third_party_unverified",
        description=(
            "核实状态。第三方笔记内容一律为 third_party_unverified；"
            "仅在经官方/专业资料核实后才可升级（后续阶段实现）。"
        ),
    )
    support_status: Literal["unassessed"] = Field(
        "unassessed",
        description=(
            "语义支持评估状态。本阶段不做语义判定，恒为 unassessed；"
            "表示「尚未评估」，而非「评估结果为不支持」。"
        ),
    )
    is_core_claim: bool = Field(
        False,
        description="是否属于文章核心论点；用于材料裁剪的重要性排序",
    )


class BodyStructure(BaseModel):
    """正文结构与表达特点（独立于 BodyClaim）。

    结构是「对整篇文章表达方式的分析」，与「正文说了什么内容」性质不同，
    因此单独存放，供后续风格研究复用。
    """

    note_id: str = ""
    opening_approach: str = Field("", description="开篇切入方式")
    narrative_structure: str = Field("", description="论述或叙事结构")
    expression_style: str = Field("", description="表达方式与语气")
    closing_approach: str = Field("", description="结尾与互动引导")
    content_type: str = Field("other", description="归类（由正文归纳，非预设标签）")
    content_type_note: str = Field("", description="归类不明确时的说明")
    structure_evidence: List[BodyEvidence] = Field(
        default_factory=list,
        description="支撑结构判断的原文片段",
    )
    structure_valid: bool = Field(
        False,
        description="是否有可定位的原文证据支撑",
    )
    uncertainties: List[str] = Field(
        default_factory=list,
        description="仅凭正文无法确定的点",
    )


class NoteBodyAnalysis(BaseModel):
    """单篇第三方笔记的正文语义分析结果。

    覆盖口径：
    - `body_chars` = 实际进入分析的正文字符数
    - `body_total_chars` = bundle 中正文的总字符数
    - `body_segmented` = 是否采用分段处理（正文超上限被切段分别分析）
    - `body_truncated` = 是否**确有正文没有进入分析**（存在内容丢失）
      分段处理但全部成功时，segmented=True 而 truncated=False。
    """

    note_id: str = ""
    title: str = ""
    body_chars: int = Field(0, description="实际进入分析的正文字符数")
    body_total_chars: int = Field(0, description="正文的总字符数")
    body_segmented: bool = Field(False, description="是否采用了分段处理")
    body_truncated: bool = Field(False, description="是否确有正文未进入分析")
    claims: List[BodyClaim] = Field(
        default_factory=list,
        description="四类内容信息；结构不在此列表",
    )
    structure: BodyStructure = Field(default_factory=BodyStructure)
    analysis_version: str = Field("", description="分析逻辑版本指纹")
    content_fingerprint: str = Field("", description="正文内容指纹")
    degraded: List[str] = Field(
        default_factory=list,
        description="降级标记；非空表示本次分析有缺失",
    )
    notes: str = Field("", description="补充说明")

    @property
    def coverage_ratio(self) -> float:
        """正文实际覆盖率（0~1）。用于验收时判断正文是否被完整处理。"""
        if self.body_total_chars <= 0:
            return 0.0
        return min(1.0, self.body_chars / float(self.body_total_chars))

    @property
    def has_valid_result(self) -> bool:
        """是否可作为缓存复用：至少有一条带可定位证据的 claim，且无硬失败。

        软失败（如部分 claim 被丢弃）**不阻止**复用 —— 剩余结果仍然有效。
        """
        if is_hard_degraded(self.degraded):
            return False
        for c in self.claims:
            if c.evidence and any(e.verified for e in c.evidence):
                return True
        return False


NoteBundle.model_rebuild()


# ── 意图分析 ResearchBrief（检索前门禁；独立旁路，不改爬虫/写稿）──────────────

BriefStatus = Literal["ready", "needs_clarification"]
BriefConfidence = Literal["high", "medium", "low"]

# 选题研究（Stage 6 A6-9）：材料使用模式。
#
# 这是**需求类型**，不是材料状态 —— 「材料存在」本身不决定路径。
#   reuse               用户指向已有材料（如"分析这批笔记"）→ 只用已有材料，不采集
#   new_crawl           用户要研究领域/趋势/最新情况         → 开展新检索，不因已有材料自动复用
#   reuse_then_supplement 先用已有材料，不够再补              → 先复用，缺口由用户确认后才定向补采
#
# None = 未提供（兼容旧调用）。旧调用一律等价 new_crawl，保持既有行为。
MaterialMode = Literal["reuse", "new_crawl", "reuse_then_supplement"]


class ResearchBrief(BaseModel):
    """
    单次任务的研究/创作意图简报。
    status 是是否允许进入检索的唯一流程控制点；confidence 仅辅助，不单独开搜。
    exclude_terms 仅允许用户明确或已确认的范围，禁止用猜测伪装消歧。
    assistant_reply 无论 status 为何都必须最终非空（校验器可兜底回填）。
    """

    status: BriefStatus = Field(
        ...,
        description="ready=可进入检索；needs_clarification=必须先确认，禁止检索",
    )
    # 排在靠前：Structured Output 时模型对前列字段注意力更强
    assistant_reply: str = Field(
        "",
        description=(
            "【必填】给用户看的自然语言回复（像懂行的朋友）；"
            "澄清与 ready 确认都要写。不要复述字段清单，不要表单腔。"
        ),
    )
    subject: str = Field(
        "",
        description="研究对象一句话；歧义未解时可空或写「待确认」",
    )
    domain: str = Field(
        "",
        description="领域标签，如文学阅读 / 电竞；未明确可空",
    )
    task_goal: str = Field(
        "",
        description=(
            "用户本次希望完成的任务（创作/素材搜集/领域调研等），不限定必须发帖。"
            "兼容总线字段：保留完整旧语义与历史消费者依赖；"
            "B1 起创作交付与研究请求优先分别写入 creation_goal / research_request，"
            "但不得为拆分而删改本字段原有信息。"
        ),
    )
    creation_goal: str = Field(
        "",
        description=(
            "可选。用户最终希望为读者交付的创作内容/价值（写什么给谁解决什么）。"
            "无写稿意图或尚不足以判断时必须为空；"
            "用户明确要求辟谣/事实辨析/官方与民间说法对照时，辨析本身可以是合法创作目标。"
        ),
    )
    research_request: str = Field(
        "",
        description=(
            "可选。用户主动提出的研究请求（查找/核实/补充哪些事实或背景）。"
            "不等于 Assessment 输出的 research_targets；"
            "无明确外部事实研究需求时为空，勿为填字段而编造。"
        ),
    )
    content_angle: str = Field(
        "",
        description="希望从哪个角度收集素材；尚未确定时允许为空",
    )
    aliases: List[str] = Field(
        default_factory=list,
        description="正名、别名、作者名等",
    )
    search_keywords: List[str] = Field(
        default_factory=list,
        description="可执行的检索词；覆盖不同表达，不硬凑数量",
    )
    relevance_terms: List[str] = Field(
        default_factory=list,
        description="相关性提示词，辅助评分，不作标题硬过滤",
    )
    exclude_terms: List[str] = Field(
        default_factory=list,
        description="硬排除项：仅用户明确或确认后的范围；禁止猜测填充",
    )
    audience_hint: str = Field(
        "",
        description="受众粗画像；优先来自账号配置，可空",
    )
    confidence: BriefConfidence = Field(
        "medium",
        description="辅助置信度；不单独决定是否检索",
    )
    ambiguity_notes: str = Field(
        "",
        description="若有歧义，列出候选理解",
    )
    clarifying_question: str = Field(
        "",
        description=(
            "needs_clarification 时的短追问（可与 assistant_reply 同义或为其精简）；"
            "门禁字段，内容由模型按语境自拟，勿套固定句式"
        ),
    )
    need_user_confirm: bool = Field(
        False,
        description="与 status 对齐的辅助标记；门禁以 status 为准",
    )
    # --- CreatorMemory（Stage 4）：选题研究侧的账号既往经验 ---
    creator_memory_context: str = Field(
        "",
        description=(
            "账号既往经验（选题研究专用上下文块）。"
            "仅在用户显式开启 use_creator_memory 且账号已绑定时填充；"
            "为空表示未引用任何账号经验。"
        ),
    )
    creator_memory_ids: List[str] = Field(
        default_factory=list,
        description="本轮实际引用的记忆 id 列表（供前端展示与追溯）",
    )
    # --- 选题研究（Stage 6 A6-9）：材料使用模式 ---
    #
    # 可选字段（None = 未提供），旧调用行为完全不变（等价 new_crawl）。
    # 由**后端**消费：后端核实材料引用、加载结果、过滤无效材料后执行实际路径选择。
    # 前端不根据材料数量自行分流。
    material_mode: Optional[MaterialMode] = Field(
        None,
        description=(
            "材料使用模式（需求类型，非材料状态）："
            "reuse=只分析当前会话已有材料，不采集；"
            "new_crawl=按用户需求开展新检索，不因已有材料自动复用；"
            "reuse_then_supplement=先分析已有材料，发现证据缺口后向用户提出补充建议，"
            "仅在用户确认后才定向补采。"
            "未提供（None）时保持旧行为，等价 new_crawl。"
        ),
    )

    @model_validator(mode="after")
    def _enforce_brief_rules(self) -> "ResearchBrief":
        if self.status == "needs_clarification":
            q = (self.clarifying_question or "").strip()
            reply = (self.assistant_reply or "").strip()
            if not q and reply:
                self.clarifying_question = reply
                q = reply
            if not reply and q:
                self.assistant_reply = q
                reply = q
            if not q:
                raise ValueError(
                    "status=needs_clarification 时必须提供 clarifying_question 或 assistant_reply"
                )
            if self.exclude_terms:
                raise ValueError(
                    "status=needs_clarification 时不允许填写 exclude_terms"
                    "（禁止用猜测排除代替确认）"
                )
            return self

        # ready
        subject_ok = bool((self.subject or "").strip()) and (
            self.subject.strip() not in ("待确认", "未知", "不清楚")
        )
        domain_ok = bool((self.domain or "").strip())
        if not (subject_ok or domain_ok):
            raise ValueError(
                "status=ready 时必须提供明确的 subject 或 domain（研究范围）"
            )
        if not (self.task_goal or "").strip():
            raise ValueError("status=ready 时必须提供非空 task_goal")
        keywords = [k.strip() for k in (self.search_keywords or []) if str(k).strip()]
        # --- 选题研究（Stage 6 A6-9）：按 material_mode 条件校验 search_keywords ---
        #
        # 背景：search_keywords 原为所有 ready 任务的必填项，但 material_mode=reuse
        # 表示**不检索**（只分析当前会话已有材料）。为纯复用任务编造检索词会污染数据语义，
        # 因此按 mode 有条件放宽。
        #
        #   reuse                → 不要求（不检索）
        #   new_crawl            → 必须非空（新检索需要关键词）
        #   reuse_then_supplement→ 初始不要求；用户确认定向补采时另行校验补采 query
        #   None（未提供）       → 保持原规则（兼容旧调用）
        #
        # 硬约束：不得为通过校验而生成虚假关键词；不得借此修改其他字段的既有校验语义。
        if self.material_mode == "reuse":
            self.search_keywords = keywords  # 允许为空
        elif self.material_mode == "reuse_then_supplement":
            self.search_keywords = keywords  # 初始允许为空
        else:
            # new_crawl 或 None（未提供）：保持原规则
            if not keywords:
                raise ValueError("status=ready 时必须提供可执行的 search_keywords")
            self.search_keywords = keywords
        if self.need_user_confirm:
            raise ValueError(
                "status=ready 时 need_user_confirm 不得为 true；应改为 needs_clarification"
            )
        # ready 也必须有口语回复；模型漏填时用任务目标兜底，避免前端半模板
        if not (self.assistant_reply or "").strip():
            goal = (self.task_goal or "").strip()
            subj = (self.subject or "").strip() or "这个方向"
            angle = (self.content_angle or "").strip()
            self.assistant_reply = (
                f"我按「{subj}」来理解了"
                + (f"（{angle}）" if angle else "")
                + (f"，想达成：{goal}" if goal else "")
                + "。确认后可以点下方开始找参考笔记；不对直接说。"
            )
        return self


# ── 研究会话 / 创作交接（阶段 1；轻量 JSON，不重复存全文）──────────────────

# ── S5：用户对研究发现的选择（**只含 finding_id / status / note**）──────────
#
# ⚠️ 与 `research_topics` **物理分离** —— 前端无法通过它修改证据或结论。
# ⚠️ `input_fingerprint` 绑定到**哪一版**研究结果：
#    指纹变化时旧选择会被**物理清空**（见 `session_store.patch_session`）。


class ResearchFindingSelection(BaseModel):
    """单条发现的用户取舍。**不含任何模型生成内容**。"""

    finding_id: str
    status: Literal["accepted", "excluded", "undecided"] = "undecided"
    note: str = ""


class ResearchFindingsSelection(BaseModel):
    """用户对本次研究发现的取舍（**存储形态**）。

    ⚠️ `input_fingerprint` 绑定到**哪一版**研究结果：
    指纹变化时旧选择会被**物理清空**（见 `session_store.patch_session`）。

    ⚠️ S6：`result_version` 绑定到**哪一次**研究结果。
    版本比指纹**更精确**：同样的输入重新研究会得到**新的版本**，
    此时旧选择必须失效。版本变化时旧选择同样被**物理清空**。
    """

    input_fingerprint: str = ""
    # S6：本次选择所确认的**研究结果版本**（随机、不透明）
    result_version: str = ""
    selections: List[ResearchFindingSelection] = Field(default_factory=list)
    updated_at: str = ""


class ResearchFindingsSelectionRequest(BaseModel):
    """前端提交的用户选择（**不含指纹**）。

    ⚠️ 前端**不需要**知道输入指纹 —— 后端在写入时**自动绑定当前研究结果**。
    这样既保证「用户确认的是哪一版结果」，又不把内部状态暴露给前端。

    S6：可选携带 `result_version`（前端从读取接口拿到的版本，原样回传）。
    - 提供且与当前版本一致 → 通过版本校验
    - 提供且不一致 → **409**（旧页面 / 过期页面）
    - 不提供 → 仍要走 finding 成员校验（旧页面同样受保护）
    """

    selections: List[ResearchFindingSelection] = Field(default_factory=list)
    # S6：本次选择所对应的研究结果版本（可选；仅用于并发 / 过期校验）
    result_version: str = ""


ResearchSessionStage = Literal[
    "created",
    "clarifying",
    "brief_ready",
    "running",
    "materials_ready",
    "opportunities",
    # 摸底样本就绪（理解层）；勿与「可去写稿」混淆
    "sample_ready",
    # 研讨已收敛意向，可发起定向采集
    "intent_ready",
    # 定向弹药就绪（或用户显式跳过补采），可去写稿
    "evidence_ready",
    "confirmed",
]


class IntentPack(BaseModel):
    """样本研讨收敛出的创作意向（理解层产物；写稿前再配证据包）。"""

    confirmed_title: Optional[str] = None
    confirmed_angle: Optional[str] = None
    kept_sample_note_ids: List[str] = Field(default_factory=list)
    targeted_keywords: List[str] = Field(
        default_factory=list,
        description="定向采集关键词；宜短（核心词+限定），防过碎 0 召回",
    )
    writing_constraints: Optional[str] = None
    ready_for_targeted_crawl: bool = False
    allow_write_with_samples: bool = Field(
        False,
        description="用户显式选择「仅用已选样本去写稿」时为 True",
    )
    source: str = "chat_consensus"
    # ── S8 批次 4 · 出口③：创作承诺的**任务归属** ────────────────────────
    # ⚠️ 记录「这份创作承诺是**哪个任务**确认的」。
    # ⚠️ 用途：判定 `confirmed_title` / `confirmed_angle` /
    #    `selected_opportunity` 是**当前任务**的有效承诺，
    #    还是**上一轮任务残留**（计划 §7.4 的「当前任务校验」）。
    # ⚠️ **不新增 stage**、**不新增**平行状态体系 —— 只多一个可选字段。
    # ⚠️ 缺省（历史会话）⇒ 无法证明归属 ⇒ 后端**保守拒绝**交接。
    creation_commit_task_id: Optional[str] = None


class MaterialNoteMeta(BaseModel):
    """单条材料在会话中的角色标记（摸底 vs 定向弹药）。

    ⚠️ **A 方案（2026-11-26）**：`selected_for_writing` 是**三态**语义：

    | 值 | 含义 |
    |---|---|
    | `None` / 字段缺失 | **从未有过选材标记**（历史会话）⇒ 后端回退全量 `note_ids` |
    | `False` | 用户**主动取消**选择 |
    | `True` | 用户**明确选中** |

    ⚠️ 之前是 `bool = False` ⇒ Pydantic 在 API 边界把「字段缺失」补成 `False`
    ⇒ 「历史会话」与「用户主动取消全部」变得**不可区分**
    ⇒ 前端显示 0 篇、后端却交付全部材料。

    ⇒ 必须用 `Optional[bool] = None` 让「未设置」能穿过 API 边界。
    """

    note_id: str
    crawl_phase: Literal["exploratory", "targeted"] = "exploratory"
    # ⚠️ `None` = 未设置（历史会话）；`False` = 用户主动取消；`True` = 明确选中
    selected_for_writing: Optional[bool] = None
    run_id: Optional[str] = None


class MaterialChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    conversation_context: Optional[str] = None


class MaterialChatResponse(BaseModel):
    assistant_reply: str
    intent_pack: Optional[IntentPack] = None
    selected_opportunity: Optional["SelectedOpportunityRef"] = None
    session: Optional["ResearchSessionRecord"] = None
    need_supplement_crawl: bool = False
    suggested_supplement_query: Optional[str] = None


class ResearchSessionMessage(BaseModel):
    """会话内对话/动作事件（非 human_feedback 替代品）。"""

    role: Literal["user", "assistant", "system"] = "user"
    content: str = ""
    kind: str = Field(
        "chat",
        description="chat|status|clarify|action|error 等；前端可扩展",
    )
    at: str = ""
    run_id: Optional[str] = None
    action: Optional[str] = Field(
        None,
        description="关联动作：preview|start_run|reanalyze|supplement|confirm 等",
    )
    ref_id: Optional[str] = Field(
        None,
        description="关联 id：preview_id / opportunity_preview_id / handoff_id 等",
    )


class EvidenceRefs(BaseModel):
    """
    材料引用：run_id（主）+ run_ids（多轮）+ note_ids。
    note_ids 可为 URL 抽出的 id，或稳定合成 id「{run_id}#{index}」（无 URL 时）。
    notes 为逐条角色标记；旧数据无 notes 时 handoff 回退为全量 note_ids。
    解析见 handoff_store.resolve_evidence_items / stable_item_id。
    """

    run_id: Optional[str] = None
    run_ids: List[str] = Field(default_factory=list)
    note_ids: List[str] = Field(default_factory=list)
    notes: List[MaterialNoteMeta] = Field(default_factory=list)


class CrawlPreviewAnchor(BaseModel):
    """恢复确认开搜所需的预览锚点（与 /local-crawl/previews|/runs 契约对齐）。"""

    preview_id: Optional[str] = None
    scope_fingerprint: Optional[str] = None
    composed_query: str = ""
    effective_keywords: List[str] = Field(default_factory=list)
    # 启动 run 时用于指纹校验的范围字段快照（user_query/clarification/keywords/…）
    scope_body: Dict[str, Any] = Field(default_factory=dict)
    expires_at: Optional[str] = None


class SelectedOpportunityRef(BaseModel):
    """已选方向追溯 + 可选完整快照（创建 handoff 时写入，供 preview 过期后恢复）。"""

    preview_id: Optional[str] = None
    index: Optional[int] = None
    title: Optional[str] = None
    snapshot: Optional[OpportunityCandidate] = Field(
        None,
        description="确认时固化的 OpportunityCandidate；有则 Writer 不再依赖 preview 落盘",
    )


class ResearchSessionSummary(BaseModel):
    """历史会话列表项（轻量，不含 messages 全文）。"""

    research_session_id: str
    task_label: str = ""
    user_goal_raw: str = ""
    stage: ResearchSessionStage = "created"
    active_run_id: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    message_count: int = 0


class ResearchSessionCreateRequest(BaseModel):
    user_goal_raw: str = ""
    account_id: Optional[str] = None
    # ── 模块 C：研究路径（**仅创建时**可指定，创建后不可变）──────────────
    # ⚠️ 缺省 "creation" ⇒ 旧调用方零改动。
    # ⚠️ 服务端校验（`session_store.normalize_research_path`）⇒ 非法值 422。
    research_path: Literal["creation", "insight"] = "creation"


class ResearchSessionPatchRequest(BaseModel):
    user_goal_raw: Optional[str] = None
    # ⚠️ **刻意不含 `research_path`** —— 研究路径创建后不可变（决策 13）。
    #    前端 PATCH 改不了，服务端也没有对应通道。
    research_brief: Optional[ResearchBrief] = None
    stage: Optional[ResearchSessionStage] = None
    active_run_id: Optional[str] = None
    append_run_id: Optional[str] = None
    material_refs: Optional[EvidenceRefs] = None
    opportunity_preview_id: Optional[str] = None
    selected_opportunity: Optional[SelectedOpportunityRef] = None
    intent_pack: Optional[IntentPack] = None
    open_questions: Optional[List[str]] = None
    limitations: Optional[List[str]] = None
    append_message: Optional[ResearchSessionMessage] = None
    account_id: Optional[str] = None
    crawl_preview: Optional[CrawlPreviewAnchor] = None
    clear_crawl_preview: bool = False
    allow_fictional_experience: Optional[bool] = None
    creator_experience: Optional[str] = None
    # S5：用户对研究发现的选择（**只含 finding_id / status / note**）。
    # ⚠️ 前端**不传**指纹 —— 后端自动绑定当前研究结果。
    #    保存后若研究结果被重新生成（指纹变化）→ 旧选择被**物理清空**。
    research_findings_selection: Optional[ResearchFindingsSelectionRequest] = None
    # ── 模块 C · P4：洞察补采建议（**独立字段**）──────────────────────────
    # ⚠️ **只**洞察会话可写（服务端按 `research_path` 拦截）。
    # ⚠️ 与创作路径的 `research_supplement` **语义不同**（洞察不攒写稿弹药）。
    insight_supplement: Optional[Dict[str, Any]] = None
    # ── S8 批次 4：出口①「结束研究」────────────────────────────────────
    # ⚠️ ISO 时间戳 = 用户**明确**点击「结束研究」的时刻。
    # ⚠️ 传 `null` ⇒ **清除**标记（重新打开会话继续研究）。
    # ⚠️ **不新增 stage**（计划 §7.1）；**不**隐含「进入 Writer」。
    research_closed_at: Optional[str] = None


# ── 选题研究：研究发现结果契约（Stage 6 A6-9）──────────────────────────────
#
# 设计约束（S1 已锁定）：
#   1. 计数**全部由后端从 evidence 重算**，绝不采信 LLM 输出。
#   2. 置信措辞由**后端按规则生成**，不由 LLM 自由填写。
#   3. 证据可信度有两层含义，必须分别表达（见 ResearchEvidenceRef 字段说明）。
#   4. 单篇材料允许形成发现，但**不得**表述为跨帖共性/领域普遍规律。


class ResearchEvidenceRef(BaseModel):
    """
    单条证据引用（选题研究）。

    ## 可信度分层 —— 两层含义必须分开，不可混为一谈

    | 校验层次                                    | 选题研究能否做到 |
    |-------------------------------------------|----------------|
    | 摘录是否真实存在于对应 Bundle 的评论/正文中      | ✅ 可以           |
    | 摘录是否唯一匹配（0 或多义则拒绝）                   | ✅ 可以           |
    | 证据 note_id 是否属于本次研究材料                    | ✅ 可以           |
    | 采集期是否独立验证「评论确实属于该笔记」               | ❌ **不能**        |

    `verified=True` 的**唯一含义**是：摘录已在对应材料中找到并通过唯一匹配校验。
    它**不表示**评论经过了采集期归属验证（Module B 的 `attribution_ok` 语义），
    **不得**在任何展示层被解读为「归属已验证」。

    `source` 为自由字符串，应如实反映取材路径（不沿用 Module B 的
    `opencli_comments` —— 那是 Module B 自有账号采集链路的取值）。
    """

    note_id: str
    kind: Literal["body", "comment"] = "comment"
    excerpt: str = ""
    # 逐字命中的原文片段（可能因长度上限被截断为原文前缀）
    comment_id: Optional[str] = None
    source: str = "research_bundle"
    # 摘录校验结果：True = 摘录已在对应材料中唯一命中。
    # **不表示**采集期归属验证（见类说明）。
    verified: bool = False
    # 模型生成的证据标识（同一发现内唯一）
    evidence_id: Optional[str] = None


class ResearchFinding(BaseModel):
    """
    一条研究发现 —— 交付给用户的最小单元。

    必须能回答 5 个问题（缺一不可）：
      ① 发现了什么          → finding
      ② 为什么得出这个结论   → why
      ③ 有什么实际材料支持   → evidence + note_count / evidence_count / comment_evidence_count
      ④ 这个结论有什么局限   → limitations
      ⑤ 用户接下来可以做什么   → next_actions
    """

    finding_id: str = ""
    # 主题名（短）
    title: str = ""
    # ① 发现了什么
    finding: str = ""
    # ② 为什么得出这个结论
    why: str = ""
    # ③ 支撑材料（后端重算计数，绝不采信 LLM）
    #
    # ⚠️ `evidence` 是支持证据与反例的**合并展示列表**。
    # 当同一摘录同时出现在支持侧与反例侧时（现有校验允许这种情况，
    # 只记 `EVIDENCE_SIDE_MISMATCH:duplicate_evidence_id` 而**不丢弃**任何一侧），
    # 合并列表中该条会出现**两次**（两侧都保留，**不静默删除反例**）。
    # 因此 `evidence_count` 按**去重后**条数计，**不等于** `len(evidence)`。
    #
    # 展示层若需区分正反证据，应读 `supporting_evidence` / `counter_evidence`，
    # **不要从 `evidence` 的顺序推断**。
    evidence: List[ResearchEvidenceRef] = Field(default_factory=list)
    note_count: int = 0
    evidence_count: int = 0
    comment_evidence_count: int = 0
    # ── 正反证据分离（S3-B · D1）────────────────────────────
    # 支持证据（已核验）。与 `counter_evidence` 共同构成 `evidence`。
    supporting_evidence: List[ResearchEvidenceRef] = Field(default_factory=list)
    # 反例（已核验）。**不得**计入支持证据口径。
    counter_evidence: List[ResearchEvidenceRef] = Field(default_factory=list)
    # 交付展示的**支持证据条数**（后端重算，绝不采信模型）。
    # ⚠️ 口径（审查修正 2）：这是用户**实际能看到**的支持证据条数
    #    （映射层「转换 → 去重 → 裁剪」后），**可能小于**档位判定所用的
    #    「完整通过校验的支持证据数量」。二者不可混用。
    supporting_evidence_count: int = 0
    # 支持证据涉及的去重笔记数（**不含**反例；置信判定口径）
    supporting_note_count: int = 0
    # 发现种类（fact / observation / hypothesis）
    # ⚠️ Optional + 默认 None：旧记录没有该字段时**不得**擅自归类为 observation
    kind: Optional[Literal["fact", "observation", "hypothesis"]] = None
    # 置信措辞：后端按规则生成，**不由 LLM 自由填写**
    confidence_phrase: str = ""
    # ④ 这个结论的局限
    limitations: str = ""
    # ⑤ 用户接下来可以做什么（后端按条件生成）
    next_actions: List[str] = Field(default_factory=list)
    # 证据强度（由 confidence_phrase 映射，供 Writer 交接使用）
    evidence_strength: Literal["strong", "medium", "weak"] = "weak"
    # 材料范围提示：单篇观察不得表述为跨帖共性
    scope_hint: str = ""


class ResearchFindingsSnapshot(BaseModel):
    """用户选定的研究发现在交接中的快照（**独立于** `selected_opportunity`）。

    ## 定位
    **纯传输层容器** —— 不是新的业务领域模型，不是新的 Agent。
    内层直接复用 `ResearchFinding` / `ResearchEvidenceRef`
    （**已验证与真实 `session.research_topics.findings[]` 字段零差集、无损往返**）。

    ## 为什么复用而不重新定义
    手写字段白名单会**静默丢弃**原始研究信息
    （如 `evidence` / `note_count` / `evidence_count` / `comment_evidence_count` /
    `supporting_evidence_count` / `supporting_note_count` / `next_actions`）。
    复用现有契约 ⇒ **结构上不可能丢字段**。

    ## 与 `selected_opportunity` 的关系
    - `selected_opportunity` —— 用户确认的**创作方向**（写什么角度）
    - `research_findings_snapshot` —— 用户确认采用的**研究结论与证据依据**（凭什么这么说）

    两者**并存、互不覆盖**，在 Writer 的 `task_context` 中汇合。

    ## 版本绑定
    `result_version` / `input_fingerprint` 标识这份快照对应**哪一版**研究结果，
    下游可独立验证。
    """

    result_version: str = ""
    input_fingerprint: str = ""
    findings: List[ResearchFinding] = Field(default_factory=list)
    # 用户针对各条 accepted 发现留下的补充说明。
    # ⚠️ 键为 `finding_id`；**只保存 accepted 发现**的非空备注。
    # ⚠️ 这是**唯一**为保留用户备注而新增的字段 ——
    #    不为此另建传输层 DTO，也不修改 `ResearchFinding` 契约。
    selection_notes: Dict[str, str] = Field(default_factory=dict)


class ResearchScope(BaseModel):
    """研究范围与能力边界 —— 必须如实披露，不得隐去。"""

    keywords: List[str] = Field(default_factory=list)
    total_candidates: int = 0
    notes_used: int = 0
    # ⚠️ 语义澄清（审查修正 2）：
    # `comments_analyzed` 是**本轮实际发起**的评论快照分析次数（全局单值），
    # 与 `comments_analyzed_lower_bound`（历史快照分析范围下界之和）
    # 和 `comments_shown`（本轮展示条数之和）**是三个不同的量**，不可互相替代。
    comments_analyzed: int = 0
    comments_reused: int = 0
    # 本次使用的各笔记历史评论分析快照中，可确认的分析数量**下界之和**
    # （按唯一 note_id 去重）。⚠️ 这是**历史快照**的分析范围，
    # **不得**表述为「本轮实际分析了 N 条评论」。
    #
    # ⚠️ 三态语义（审查修正 1）：
    # - `None` = **历史数据没有记录**（没有任何篇有可确认的分析数量）
    # - `0`   = **确实为 0**（有记录，但可确认的分析数量是 0）
    # - `>0`  = 已知下界之和（**仍是下界**，不是精确值）
    #
    # ⚠️ 判据是 `SingleNoteCommentAnalysis.status == "success"`，
    #    **不是** `comments_used is None` —— 已核实 `comments_used: int = 0`
    #    （非 Optional），skipped/failed 的 0 是**缺省值**而非「确认为 0」。
    comments_analyzed_lower_bound: Optional[int] = None
    # 本轮实际提供给综合器的评论原文条数**之和**（按唯一 note_id 去重）。
    # ⚠️ 这**不是**分析数量，只是示例条数；不得当作分析范围的代表样本。
    comments_shown: Optional[int] = None
    # 采样方式说明（第一版固定 engagement_order，会偏向热门材料）
    sampling: str = "engagement_order"
    # 证据能力边界 —— 恒为 false/true 常量，由后端填充
    # 采集期是否独立验证「评论属于该笔记」：选题研究**不能**做到
    evidence_attribution_verified: bool = False
    # 是否可按独立评论 ID 去重：采集层未保留真实评论 ID，故为 false
    evidence_id_dedup_available: bool = False
    # 真实评论 ID 可用性（同上）
    comment_id_available: bool = False


class ResearchTopicsResult(BaseModel):
    """一次研究的完整结果。"""

    summary: str = ""
    findings: List[ResearchFinding] = Field(default_factory=list)
    scope: ResearchScope = Field(default_factory=ResearchScope)
    # 本次研究的已知局限（含证据能力边界、采样偏差等）
    limitations: List[str] = Field(default_factory=list)
    # 降级标记（如部分评论快照复用失败）
    degraded: List[str] = Field(default_factory=list)
    # 本次研究实际使用的材料（可追溯，禁止自动混入未选定的历史材料）
    note_ids_used: List[str] = Field(default_factory=list)
    # claims 结构覆盖状态（复用 module_b_claims_coverage；纯观测，不参与判定）
    claims_coverage_state: str = "not_applicable"
    claims_coverage_summary: Dict[str, int] = Field(default_factory=dict)
    # 生成时间（合法 ISO 时间字符串；claims coverage 判定**必须**显式传入，
    # 否则会因历史数据豁免逻辑静默退化为 not_attempted）
    created_at: str = ""


class ResearchTopicsRequest(BaseModel):
    """触发研究综合的请求体（**全部可选**）。

    ⚠️ **S8 批次 2：任务身份与授权分离**

    | 字段 | 含义 | 谁生成 |
    |---|---|---|
    | `task_id` | **本次研究请求**的身份 | 前端在**用户授权动作**时生成一次并复用 |
    | `authorized_run_id` | 本次授权对应的 run | 前端在采集 run 创建后回传 |

    ⚠️ `task_id` **不是**输入指纹 —— 同一输入的两次不同授权会得到不同 `task_id`。
    ⚠️ 前端**不得**传 `material_mode` —— 后端是唯一判定者。

    ⚠️ **S8 批次 3：补采确认**

    | 字段 | 含义 |
    |---|---|
    | `supplement_confirmed` | 用户**明确确认**了本次补采（`False` ⇒ 只产生待确认建议，**不采集**） |
    | `supplement_result_version` | 用户确认时对应的**研究结果版本**（P1 版本匹配校验） |

    ⚠️ **不得**传补采关键词 —— 后端**只**执行持久化的
    `intent_pack.targeted_keywords`（P2 / P4：实际执行的必须与用户看到的相同）。
    """

    task_id: Optional[str] = None
    authorized_run_id: Optional[str] = None
    supplement_confirmed: bool = False
    supplement_result_version: Optional[str] = None


class ResearchAuthorizationRequest(BaseModel):
    """授予研究授权的请求体。

    ⚠️ 授权**只能**由用户真实动作产生（点「开始找参考笔记」/「开始研究」）。
    ⚠️ `research_brief.status == "ready"` **不是**授权 ——
    它产生于 preview 请求，严格早于用户动作。
    """

    task_id: Optional[str] = None
    authorized_run_id: Optional[str] = None
    source: Optional[str] = None


class ResearchSessionRecord(BaseModel):
    research_session_id: str
    user_goal_raw: str = ""
    # ── 模块 C：研究路径（creation=创作研究 / insight=用户与内容洞察）─────
    # ⚠️ **创建时固化，创建后不可变** —— `session_store.patch_session`
    #    白名单**不含**本字段 ⇒ PATCH 改不了（"不做"即隔离）。
    # ⚠️ 旧会话缺省即 "creation"（向后兼容，无需数据迁移）。
    research_path: Literal["creation", "insight"] = "creation"
    research_brief: Optional[ResearchBrief] = None
    stage: ResearchSessionStage = "created"
    run_ids: List[str] = Field(default_factory=list)
    active_run_id: Optional[str] = None
    material_refs: EvidenceRefs = Field(default_factory=EvidenceRefs)
    opportunity_preview_id: Optional[str] = None
    selected_opportunity: Optional[SelectedOpportunityRef] = None
    intent_pack: Optional[IntentPack] = None
    open_questions: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)
    messages: List[ResearchSessionMessage] = Field(default_factory=list)
    account_id: Optional[str] = None
    crawl_preview: Optional[CrawlPreviewAnchor] = None
    # 任务级经历授权（与 Direct 对齐；旧会话缺省视为允许虚构、经历空）
    allow_fictional_experience: bool = True
    creator_experience: str = ""
    # 阶段 2：外部事实研究（可选；旧会话缺省 None，向后兼容）
    external_research_assessment: Optional[Dict[str, Any]] = None
    external_fact_block: Optional[Dict[str, Any]] = None
    external_research_status: Optional[str] = None
    external_research_updated_at: Optional[str] = None
    external_research_context_fingerprint: Optional[str] = None
    # 阶段 6 A6-9：选题研究结果（研究发现 + 证据 + 计数 + 范围/局限披露）。
    # 存 session 而非新建存储层；旧会话缺省为 None，向后兼容。
    research_topics: Optional[ResearchTopicsResult] = None
    # ── 历史遗留：旧洞察报告容器（**只读兼容，不再生成**）────────────────
    # ⚠️ 旧机制已退出：不再生成、不再写入、不参与聊天 / 报告读取 / 报告入口 /
    #    新报告生成判断。这里保留字段只为让**历史会话 JSON** 仍能安全反序列化。
    # ⚠️ 历史数据保留，不批量删除、不迁移。
    # ⚠️ 旧会话缺省为 None，向后兼容。
    exploration_report: Optional[Dict[str, Any]] = None
    # ── 报告归属 Run（一个会话只生成一份新报告）────────────────────────────
    # ⚠️ 新报告（`data/raw/research_runs/{run_id}/report_layer.json`）生成时固定写入。
    #    之后读取报告**只认这个字段**，不再扫描目录或猜「最新 run」。
    # ⚠️ 与 `exploration_report`（历史遗留容器）**无关**：新机制的判断不依赖它。
    # ⚠️ 旧会话缺省为 None，向后兼容。
    report_run_id: Optional[str] = None
    # ── 模块 C · P4：洞察补采建议（**独立于** `research_supplement`）────────
    # ⚠️ 创作路径的补采建议写 `research_supplement` + `intent_pack.targeted_keywords`
    #    （**创作语义**：补采是为了攒写稿弹药）。
    # ⇒ 洞察的补采建议**必须独立**，否则会把「定向弹药」语义带进洞察。
    # ⚠️ 洞察会话**只写**这个字段；**绝不**写 `intent_pack`。
    # ⚠️ 结构：`{status, keywords, reason, created_at}`；
    #    `status`：`pending`（待用户确认）/ `done` / `stale`。
    insight_supplement: Optional[Dict[str, Any]] = None
    # ── S8 批次 2：用户授权 + 研究任务身份 ──────────────────────────────
    # ⚠️ **与 `research_topics` 物理分离** —— 前端**不得**通过它们改写研究结果。
    # ⚠️ `research_authorization.granted` 是「用户已授权本次研究」的**唯一**依据；
    #    `research_brief.status == "ready"` **不是**授权。
    research_authorization: Optional[Dict[str, Any]] = None
    # ⚠️ 任务身份（重试 ⇒ 同一任务）。**不是**输入指纹。
    research_task_id: Optional[str] = None
    # ── S8 批次 4.5 · M2-e：结构化方向候选（可点方向卡）────────────────
    # ⚠️ discovery-brief 时**一次性落盘** ⇒ 点选时**只读它**（不重跑 LLM）。
    # ⚠️ 旧会话缺省为空 ⇒ 前端不展示方向卡（**向后兼容**）。
    direction_candidates: List[Dict[str, Any]] = Field(default_factory=list)
    # ── S8 批次 3：补充研究（补采）闭环 ────────────────────────────────
    # ⚠️ **待确认的补采建议**（含**版本关联**：这组关键词对应哪一版研究结果）。
    #    `status`：`pending`（待用户确认）/ `done`（已补采）/ `stale`（结果已更新 ⇒ 失效）。
    # ⚠️ 前端**只读**它来判断「补采入口是否仍有效」—— **不得**通过它改写研究结果。
    research_supplement: Optional[Dict[str, Any]] = None
    # ⚠️ 本次研究任务已完成了几轮用户确认的补采（**单轮上限**的判定依据）。
    research_supplement_rounds: int = 0
    # ── S8 批次 4：出口①「结束研究」────────────────────────────────────
    # ⚠️ **轻量**标记：ISO 时间戳 = 用户**明确**点击「结束研究」的时刻。
    # ⚠️ `None` / `""` ⇒ 未结束。
    # ⚠️ **不新增 stage**（计划 §7.1）—— 它**不是**研究状态，
    #    只是「用户明确结束本轮研究」这个**操作**的留痕。
    # ⚠️ **不改变**研究结果 / Findings / 材料；**不**隐含「进入 Writer」。
    research_closed_at: Optional[str] = None
    # ── S8 批次 4.5 · M2-g：「本会话处在第一轮」标记 ────────────────────
    # ⚠️ **后端权威**：在第一轮摸底采集完成时写 True，进入第二轮时写 False
    #    （见 `routes_research_session.sync_run_materials`）。
    # ⚠️ **前端只读它**判断「这轮该不该有正式 Findings」—— 前端**不**自己推导。
    # ⚠️ `None` = 老会话（批次 2 之前创建）⇒ 前端按「不特化」处理（不改变既有行为）。
    first_round: Optional[bool] = None
    # ── S8 批次 4.5 · M2-a：「第二轮定向研究已完成」标记 ──────────────────
    # ⚠️ **必须声明在这里** —— `ResearchSessionRecord` 是 Pydantic 模型，
    #    **未声明的字段会被静默丢弃** ⇒ 前端拿不到 ⇒ 写稿就绪判定永远为「否」。
    # ⚠️ 内容（见 `creation_commit.mark_deep_dive_done`）：
    #    `task_id`（产出它的那次任务）+ `direction`（针对哪个方向）+
    #    `result_version`（对应哪一版研究结果）+ `completed_at`。
    # ⚠️ 换方向 / 换任务 ⇒ 标记失效（前端 `isWriteReady` 判 `stale_*`）。
    deep_dive: Optional[Dict[str, Any]] = None
    created_at: str = ""
    updated_at: str = ""


# ── S5：研究结果读取 API（面向用户的语义层）─────────────────────────────
#
# 设计约束：
#   1. **不把内部字段直接搬给前端** —— `evidence_strength` / `claims_coverage_*` /
#      `kind` / `verified` 等是后端语义，前端看到的是「发现、依据、反例、局限」。
#   2. `comment_id` 与 `attribution_ok` **从不**对外 —— 采集层未保留真实评论 ID，
#      且选题研究**不能**验证采集期评论归属。
#   3. 本区块**只追加新模型**，不改任何既有模型。


class UserEvidence(BaseModel):
    """面向用户的单条证据。"""

    # ⚠️ 服务端生成的**定位标识**（不是 S3 的 `evidence_id`）：
    #    `evidence_id` 存在时直接沿用；缺失时由
    #    (finding_id, note_id, kind, excerpt) 生成 —— 见 research_read_service。
    locator: str = ""
    # `evidence_id` 原值（可能为空）；仅供追溯，不作为定位依据
    evidence_id: Optional[str] = None
    # `body` = 笔记正文；`comment` = 评论原文
    kind: str = "comment"
    # 原始证据摘录
    excerpt: str = ""
    # 来源笔记信息（仅元信息，不含正文）
    note_id: str = ""
    note_title: str = ""
    note_author: str = ""
    # ⚠️ True 只表示「摘录在材料中唯一命中」，**不表示**评论归属已验证
    matched_in_source: bool = False
    # S6：这条证据**现在还能不能下钻**。
    #   False = 该证据来源笔记已不在当前 Session 的材料集合中
    #        （例如研究结果过时、材料已被替换）→ 页面应**禁用**打开动作，
    #        而不是让用户点下去才失败。
    #   ⚠️ 服务端仍会独立做成员校验（403），这里是**提前告知**。
    drilldown_available: bool = True
    # 下钻不可用时的用户可读原因（简短、不含内部字段）
    drilldown_note: str = ""


class UserFinding(BaseModel):
    """面向用户的一条研究发现。"""

    finding_id: str = ""
    title: str = ""
    # ① 发现了什么
    finding: str = ""
    # ② 为什么得出这个结论
    why: str = ""
    # ③ 依据
    supporting: List[UserEvidence] = Field(default_factory=list)
    # ④ 反例
    counter: List[UserEvidence] = Field(default_factory=list)
    # ⑤ 用户可读的局限说明
    limits: str = ""
    # ⑥ 用户可读的证据强度（不暴露 strong/medium/weak 内部枚举）
    evidence_label: str = ""
    # ⑦ 类型标签：事实 / 观察 / 推测
    type_label: str = ""
    # 后端规则生成的置信措辞（本身即用户可读文本）
    confidence_text: str = ""
    # 用户可读的下一步建议
    next_actions: List[str] = Field(default_factory=list)


class UserScope(BaseModel):
    """面向用户的研究范围与统计。"""

    notes_used: int = 0
    comments_shown: Optional[int] = None
    # 「基于 12 篇笔记、45 条评论」式的可读摘要
    summary: str = ""
    sampling: str = "engagement_order"


class UserSelection(BaseModel):
    """面向用户的发现取舍（**不含**输入指纹等内部状态）。"""

    selections: List[ResearchFindingSelection] = Field(default_factory=list)
    updated_at: str = ""


class ResearchTopicsReadResponse(BaseModel):
    """读取研究结果（面向用户）。

    ⚠️ **不包含** `agent_trace`、输入指纹、`claims_coverage_*` 等内部状态。
    """

    status: str = "unknown"
    # 状态判定依据（如 `session.research_topics`）
    status_source: str = ""
    # `certain` = 确定；`inferred` = 推断；`unknown` = 无法可靠判定
    status_confidence: str = "unknown"
    # 能力边界说明（无法可靠判定时如实告知）
    capability_note: str = ""
    has_result: bool = False
    summary: str = ""
    findings: List[UserFinding] = Field(default_factory=list)
    scope: UserScope = Field(default_factory=UserScope)
    # 本次研究的已知局限
    limits: List[str] = Field(default_factory=list)
    # 降级标记
    degraded: List[str] = Field(default_factory=list)
    created_at: str = ""
    # 用户选择（仅当绑定当前研究结果时有效；否则为空）
    # ⚠️ **不含** `input_fingerprint` —— 内部状态不外泄。
    #    前端保存选择时**无需**（也不应）知道指纹 —— 后端自动绑定当前结果。
    selection: Optional[UserSelection] = None
    # ── S6：结果新鲜度 ──────────────────────────────────────────────
    # `fresh`   —— 结果仍对应当前输入（brief / intent / 材料集合均未变）
    # `stale`   —— 输入已变，结果对应的是**过去**的那份输入
    # `unknown` —— 无法判定（历史 Session 无指纹）；**不等于** fresh
    #
    # ⚠️ stale / unknown 时页面**不得**把结果当作当前结论展示，
    #    且**不得**允许确认或排除。
    freshness: str = "unknown"
    # ── S6：结果版本标识 ────────────────────────────────────────────
    # 随机、不透明；标识「这一份研究结果」。
    # 前端**只在内部保存并回传**（提交选择时带回），**不展示**给用户。
    # ⚠️ 不是访问凭据 —— 仅用于并发 / 过期校验。
    result_version: str = ""


class EvidenceDrilldownResponse(BaseModel):
    """证据下钻：回到原始材料核实。"""

    # 是否成功定位到原文
    matched: bool = False
    # 未匹配原因：bundle_missing / excerpt_not_located / ambiguous_match
    reason: str = ""
    finding_id: str = ""
    locator: str = ""
    # 该证据属于哪一侧：supporting / counter
    side: str = ""
    kind: str = ""
    excerpt: str = ""
    # 来源笔记信息（元信息）
    note_id: str = ""
    note_title: str = ""
    note_author: str = ""
    note_url: Optional[str] = None
    note_metrics: Dict[str, Any] = Field(default_factory=dict)
    # 命中的原文（仅命中那一条 + 有限上下文）
    source_text: str = ""
    # 在 `comments_raw` 中的**顺序位置**（⚠️ **不是**平台评论 ID）
    source_index: Optional[int] = None
    before: List[str] = Field(default_factory=list)
    after: List[str] = Field(default_factory=list)
    # ⚠️ 证据能力边界（如实告知，不得省略）
    capabilities: Dict[str, Any] = Field(default_factory=dict)


class ResearchNoteIndexItem(BaseModel):
    """S6：材料索引条目（**只读**，不含正文）。

    抽屉里的「材料（N）」是**索引**，不是第二个工作台：
    只列元信息，正文由 `ResearchNoteDetail` 按需加载。
    """

    note_id: str = ""
    title: str = ""
    author: str = ""
    url: Optional[str] = None
    metrics: Dict[str, Any] = Field(default_factory=dict)
    # 该材料是否取到了正文
    has_body: bool = False
    # 正文字数（用于展示「约 N 字」，不必读全文）
    body_length: int = 0
    # 本次采集保存的评论条数
    comments_collected: int = 0
    # Bundle 是否可读（false = 原件已不可用）
    available: bool = True


class ResearchNoteIndexResponse(BaseModel):
    """S6：当前 Session 的材料索引。"""

    items: List[ResearchNoteIndexItem] = Field(default_factory=list)
    count: int = 0


class MaterialSelectionRequest(BaseModel):
    """A+B：设置写稿选材集合的请求。

    ⚠️ **只收 ID 列表** —— 后端负责在锁内合并进 `material_refs`。
    前端**不得**回传完整 `material_refs`（`patch_session` 对它是整体替换，
    漏字段会清空研究材料集合 ⇒ 指纹变化 ⇒ 结果 stale）。
    """

    selected_note_ids: List[str] = Field(
        default_factory=list,
        description=(
            "本次交给写稿的笔记 ID 集合。"
            "**允许为空**（= 取消全部勾选）；每个 ID 必须属于当前研究材料集合。"
        ),
    )


class MaterialSelectionResponse(BaseModel):
    """A+B：材料选择结果。

    ⚠️ **不返回研究指纹 / freshness / result_version** ——
    那是内部实现信息。前端不需要它来完成复选框交互；
    指纹是否不变由测试通过 `compute_current_input_fingerprint()` 验证。
    状态类信息继续走已有的 `GET .../research-status`。
    """

    selected_note_ids: List[str] = Field(default_factory=list)
    selected_count: int = 0
    total_count: int = 0


class ResearchNoteDetail(BaseModel):
    """S6：材料全文阅读（**只读**）。

    ## 为什么需要

    现有只读接口都无法满足「点开一篇材料看完整正文」：
    - `GET .../reading-cards`：`body_excerpt` 被截断（220 字），且是 **run 全量**口径
    - `GET .../evidence/{fid}/{locator}`：需要 **finding 上下文**，材料卡没有

    ## 内容边界

    只返回**阅读材料所需**：正文 + 已采集评论 + 来源元信息。

    ⚠️ **不返回**内部分析对象（`comment_snapshot` / `body_analysis`）——
    那是模型的中间产物，不是原文。

    ⚠️ `comments` 是**本次采集实际保存的评论子集**，
    **不是**平台上的全部评论 —— `comments_note` 必须如实说明这一点。
    """

    note_id: str = ""
    title: str = ""
    author: str = ""
    url: Optional[str] = None
    # 互动数据（赞 / 藏 / 评）；缺失时为空 dict，**不伪造 0**
    metrics: Dict[str, Any] = Field(default_factory=dict)
    # 完整正文（**不截断**）
    body: str = ""
    # 正文是否真的取到了（空正文时为 False，用于明确提示）
    has_body: bool = False
    # 本次采集实际保存的评论（**子集**，非平台全部评论）
    comments: List[str] = Field(default_factory=list)
    comments_collected: int = 0
    # `none` = 没有采集到评论原文；`collected` = 有
    comments_state: str = "none"
    # 评论集合的如实说明（必须存在，不得省略）
    comments_note: str = ""
    # 能力边界（如实告知）
    capabilities: Dict[str, Any] = Field(default_factory=dict)


class ResearchStatusResponse(BaseModel):
    """研究状态（只依赖 Session + Run 的可靠持久化数据）。"""

    status: str = "unknown"
    status_source: str = ""
    status_confidence: str = "unknown"
    capability_note: str = ""
    has_result: bool = False
    run_id: Optional[str] = None
    run_status: Optional[str] = None
    error: Optional[str] = None


class ExternalResearchAssessRunRequest(BaseModel):
    """显式外部事实核验：判断 + 必要时执行。"""

    force: bool = False
    # ⚠️ **2026-12-02（成本优化）**：`assess_only=True` ⇒ **只判定，不联网**。
    #
    # ⚠️ 判定（1 次 LLM，实测 ~7 秒）与联网（实测 ~165 秒）成本差 20 倍 ⇒ 分开可控。
    # 中间轮（第一/二/三轮）用这个模式：把「需不需要外部核验、要核验什么」
    # 展示给用户，**不**付联网成本；写稿轮再自动跑完整流程。
    assess_only: bool = False


class ExternalResearchAssessRunResponse(BaseModel):
    session: ResearchSessionRecord
    status: str = ""
    decision: Optional[str] = None
    idempotent_hit: bool = False
    error: Optional[str] = None


class CreationHandoffCreateRequest(BaseModel):
    """从会话确认生成交接；可覆盖约束/未决问题/经历授权。"""

    constraints: str = ""
    open_questions: Optional[List[str]] = None
    force_run_id: Optional[str] = None
    allow_fictional_experience: Optional[bool] = None
    creator_experience: Optional[str] = None


class CreationHandoffRecord(BaseModel):
    handoff_id: str
    research_session_id: str
    research_brief: Optional[ResearchBrief] = None
    selected_opportunity: Optional[SelectedOpportunityRef] = None
    # ok | missing | invalid；旧 handoff 缺省视为 missing（兼容）
    opportunity_snapshot_status: Optional[str] = None
    # S7：用户选定的**研究发现快照**（独立于 selected_opportunity）。
    # ⚠️ 只含用户明确接受（accepted）的发现及其完整证据。
    # ⚠️ 旧 handoff 缺省为 None（兼容）。
    research_findings_snapshot: Optional[ResearchFindingsSnapshot] = None
    evidence_refs: EvidenceRefs = Field(default_factory=EvidenceRefs)
    intent_pack: Optional[IntentPack] = None
    aligned_intent_context: str = ""
    constraints: str = ""
    # B2：分字段传递（旧 handoff 缺省空串；完整 Brief 仍在 research_brief）
    creation_goal: str = Field(
        "",
        description="自 Brief 抽出的创作交付目标；可空",
    )
    research_request: str = Field(
        "",
        description="自 Brief 抽出的研究请求；可空；≠ research_targets",
    )
    writing_constraints: str = Field(
        "",
        description=(
            "写作纪律/硬约束（与 constraints 同源或 IntentPack 合并结果）；"
            "独立字段，勿再并入 task_goal 才能被写稿读取。"
        ),
    )
    open_questions: List[str] = Field(default_factory=list)
    confirmed_at: str = ""
    # 解析探测（创建时写入；GET 可再解析）
    evidence_resolve_ok: bool = False
    evidence_item_count: int = 0
    evidence_resolve_error: Optional[str] = None
    # 任务级经历授权（旧 handoff 缺省允许虚构、经历空）
    allow_fictional_experience: bool = True
    creator_experience: str = ""


class CreationHandoffResolveResponse(BaseModel):
    """开始创作侧：handoff + 可注入 Writer 的 items（解析失败则 items 空且 ok=false）。"""

    handoff: CreationHandoffRecord
    items: List[NoteItem] = Field(default_factory=list)
    resolve_ok: bool = False
    resolve_error: Optional[str] = None


class ReviewContract(BaseModel):
    """硬性交付契约。无 required_deliverable 时视为无硬性结构要求。"""

    required_deliverable: str = ""
    required_objects: List[str] = Field(default_factory=list)
    required_structure: str = ""
    completeness_gate: str = ""
    has_hard_requirements: bool = False
    source_excerpt: str = ""


class CompletenessReport(BaseModel):
    applies: bool = False
    core_met: bool = True
    evidence_sufficient: bool = True
    missing_requirements: List[str] = Field(default_factory=list)
    missing_evidence: List[str] = Field(default_factory=list)


class CriticReviseRequest(BaseModel):
    """独立审稿 + 最少修订；与 Writer 分角。采用权在客户端。"""

    draft_title: str
    draft_body: str
    topic: str = ""
    reason: str = ""
    audience: str = ""
    tone: str = "真实分享"
    task_context: str = ""
    audience_insights: str = ""
    account_id: Optional[str] = None
    research_subject: str = ""
    task_goal: str = ""
    content_angle: str = ""
    writing_constraints: str = ""
    aligned_intent_context: str = ""
    review_contract: Optional[ReviewContract] = None
    # ── 策略感知（2026-12-01 补齐）────────────────────────────────────
    # ⚠️ **不传 ⇒ 审稿退化为旧版单段 Prompt**，判据变弱、修订不发生。
    # ⚠️ 结果页独立审稿必须与写稿阶段**同口径**，否则用户看到「无变化」。
    strategy_reference: str = ""
    strategy_present: bool = False


class CriticDraftVersion(BaseModel):
    title: str
    body: str


class CriticIssueItem(BaseModel):
    quote: str = ""
    issue_type: str = ""
    severity: str = ""
    reason: str = ""
    material_support: str = ""
    suggested_fix: str = ""


class CriticReport(BaseModel):
    overall: str = "pass"
    summary: str = ""
    issues: List[CriticIssueItem] = Field(default_factory=list)
    elapsed_ms: Optional[int] = None
    parse_error: Optional[str] = None


class CriticReviseMeta(BaseModel):
    change_summary: str = ""
    accepted_issue_quotes: List[str] = Field(default_factory=list)
    rejected_issue_quotes: List[str] = Field(default_factory=list)
    elapsed_ms: Optional[int] = None
    skipped: bool = False
    parse_error: Optional[str] = None


class CriticReviseResponse(BaseModel):
    draft_a: CriticDraftVersion
    draft_b: CriticDraftVersion
    critic: CriticReport
    revise: CriticReviseMeta
    revised: bool = False
    changed: bool = False
    adopted_ready: bool = False
    review_status: str = "PASS"
    review_contract: Optional[ReviewContract] = None
    completeness: Optional[CompletenessReport] = None


# ── 账号创作参考档案（独立模块；不接入选题/Writer 主链路）──────────────────

ConfidenceBand = Literal["unknown", "low", "medium", "high"]
HomepageVisitStatus = Literal[
    "not_started",
    "opened",
    "login_wall",
    "unreachable",
    "failed",
]
NoteListExtractStatus = Literal[
    "not_attempted",
    "extracted",
    "empty",
    "failed",
]
SampleSourceKind = Literal["homepage_list", "user_supplement", "mixed"]
CreatorRefJobStatus = Literal[
    "queued",
    "running",
    "awaiting_url_supplement",
    "awaiting_confirmation",
    "succeeded",
    "failed",
    "interrupted",
]
CreatorRefProfileStatus = Literal["draft", "confirmed"]


class EvidenceCitation(BaseModel):
    note_id: str
    note_title: str = ""
    kind: str = "body"
    excerpt: str = ""


class ResearchLensItem(BaseModel):
    lens: str
    priority: str = "default_primary"
    applicability: str = ""
    evidence_refs: List[str] = Field(default_factory=list)
    exceptions: List[str] = Field(default_factory=list)
    confidence: ConfidenceBand = "unknown"
    confidence_reason: str = ""
    unknown: str = ""


class RetrievalPreferences(BaseModel):
    preferred_materials: List[str] = Field(default_factory=list)
    keyword_expansions: List[str] = Field(default_factory=list)
    preferred_evidence: List[str] = Field(default_factory=list)
    ranking_signals: List[str] = Field(default_factory=list)
    demote_when: List[str] = Field(default_factory=list)
    preserve_counterevidence: bool = True
    hard_excludes: List[str] = Field(default_factory=list)


class NarrativePatterns(BaseModel):
    organization: str = ""
    argument_flow: str = ""
    information_order: str = ""
    reusable_structures: List[str] = Field(default_factory=list)


class ToneAndStyle(BaseModel):
    tone: str = ""
    density: str = ""
    emotional_pace: str = ""
    traits: List[str] = Field(default_factory=list)
    taboos: List[str] = Field(default_factory=list)


class DiscussionSignals(BaseModel):
    recurring_topics: List[str] = Field(default_factory=list)
    reader_questions: List[str] = Field(default_factory=list)
    disagreements: List[str] = Field(default_factory=list)
    limitations: str = "外部账号评论不得当作自有受众记忆"
    evidence_refs: List[str] = Field(default_factory=list)


class CollectionEvidence(BaseModel):
    homepage_visit: HomepageVisitStatus = "not_started"
    list_extract: NoteListExtractStatus = "not_attempted"
    urls_extracted: int = 0
    body_ok: int = 0
    body_fail: int = 0
    comments_ok: int = 0
    comments_fail: int = 0
    sample_source: SampleSourceKind = "homepage_list"
    author_verified_count: int = 0
    author_unverified_count: int = 0
    sample_time_range: str = ""
    coverage_notes: str = ""
    scroll_rounds_used: int = 0
    max_urls: int = 0
    max_deep_reads: int = 0


class CreatorSampleRef(BaseModel):
    note_id: str
    url: str
    title: str = ""
    author: Optional[str] = None
    publish_time: Optional[str] = None
    source: Literal["homepage_list", "user_supplement"]
    author_verified: bool = False
    body_ok: bool = False
    comments_ok: bool = False
    usable_as_strong_evidence: bool = False


class AntiCopyConstraints(BaseModel):
    may_reuse: List[str] = Field(
        default_factory=lambda: [
            "抽象研究视角",
            "内容组织方式",
            "论证结构",
        ]
    )
    must_not_copy: List[str] = Field(
        default_factory=lambda: [
            "原文句子与段落",
            "标志性口头禅或独特表达",
            "具体作品情节清单的逐字复述当作范文",
        ]
    )


class CreatorReferenceProfile(BaseModel):
    """供下游读取的完整账号创作参考档案。UI 只展示摘要。"""

    profile_id: str
    version: int = 1
    status: CreatorRefProfileStatus = "draft"
    profile_name: str = ""
    creator_name: Optional[str] = None
    homepage_url: str
    creator_id: Optional[str] = None
    collection: CollectionEvidence = Field(default_factory=CollectionEvidence)
    samples: List[CreatorSampleRef] = Field(default_factory=list)
    domain: str = ""
    niche: str = ""
    audience: str = ""
    content_types: List[str] = Field(default_factory=list)
    recurring_topics: List[str] = Field(default_factory=list)
    research_lens: List[ResearchLensItem] = Field(default_factory=list)
    retrieval_preferences: RetrievalPreferences = Field(
        default_factory=RetrievalPreferences
    )
    narrative_patterns: NarrativePatterns = Field(default_factory=NarrativePatterns)
    tone_and_style: ToneAndStyle = Field(default_factory=ToneAndStyle)
    discussion_signals: DiscussionSignals = Field(default_factory=DiscussionSignals)
    anti_copy: AntiCopyConstraints = Field(default_factory=AntiCopyConstraints)
    overall_confidence: ConfidenceBand = "unknown"
    overall_confidence_reason: str = ""
    unknowns: List[str] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    confirmed_at: Optional[str] = None


class CreatorReferenceJob(BaseModel):
    job_id: str
    status: CreatorRefJobStatus = "queued"
    homepage_url: str
    homepage_visit: HomepageVisitStatus = "not_started"
    list_extract: NoteListExtractStatus = "not_attempted"
    creator_name: Optional[str] = None
    creator_id: Optional[str] = None
    error: Optional[str] = None
    min_body_notes: int = 5
    scroll_rounds: int = 4
    collection: CollectionEvidence = Field(default_factory=CollectionEvidence)
    samples: List[CreatorSampleRef] = Field(default_factory=list)
    draft_profile: Optional[CreatorReferenceProfile] = None
    confirmed_profile_id: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""


class CreatorReferenceCreateRequest(BaseModel):
    homepage_url: str


class CreatorReferenceSupplementRequest(BaseModel):
    note_urls: List[str] = Field(default_factory=list)
    force_analyze: bool = False


class CreatorReferenceConfirmRequest(BaseModel):
    profile_name: Optional[str] = None
    profile: Optional[Dict[str, Any]] = None


class CreatorReferenceRenameRequest(BaseModel):
    profile_name: str


class CreatorReferenceUpdateRequest(BaseModel):
    profile: Dict[str, Any]
    profile_name: Optional[str] = None


class RetrievalPolicy(BaseModel):
    """从 CreatorReferenceProfile 抽出的检索策略。不进 Writer/Critic。"""

    profile_id: str = ""
    profile_version: int = 0
    confidence: ConfidenceBand = "unknown"
    source_sample_count: int = 0
    source_body_ok: int = 0
    source_comments_ok: int = 0
    preferred_lenses: List[str] = Field(default_factory=list)
    secondary_lenses: List[str] = Field(default_factory=list)
    avoided_lenses: List[str] = Field(default_factory=list)
    query_expansions: List[str] = Field(default_factory=list)
    preferred_material_types: List[str] = Field(default_factory=list)
    ranking_signals: List[str] = Field(default_factory=list)
    downrank_rules: List[str] = Field(default_factory=list)
    allow_query_expansion: bool = False
    allow_ranking_bias: bool = False
    notes: str = ""


# ── Direct（开始创作）任务：独立于 ResearchSession / handoff ──────────────────

DirectTaskStage = Literal[
    "idle",
    "analyzing",
    "needs_clarification",
    "plan_ready",
    "crawling",
    "results_ready",
    "insights_ready",
    "angle_selection",
    "angle_confirmed",
    "writing",
    "done",
    "failed",
]

# M3-B：材料覆盖诊断用户可见状态（≠ writer_status；≠ 交付已兑现）
DeliveryDiagStatus = Literal[
    "ok",
    "gaps",
    "conflict_unresolved",
    "not_applicable",
    "unavailable",
]


class DirectTaskCreateRequest(BaseModel):
    subject: str = ""
    user_goal: str = ""
    content_angle: str = ""
    writing_constraints: str = ""
    account_id: Optional[str] = None
    # True：允许虚构第一人称亲历叙事（默认开；≠伪造第三方来源）
    allow_fictional_experience: bool = True
    # True：创建后立即意图分析（默认）
    analyze_now: bool = True
    # --- CreatorMemory（Stage 4 / P2）：用户主动开启才注入 ---
    # 默认 False：不开启则 Writer 完全不读取、不注入任何 CreatorMemory。
    use_creator_memory: bool = False
    # 内容方向 id（必须来自真实分析结果的 ContentDirection.direction_id）。
    # 空列表 → 方向级经验不注入（账号级经验不受影响）。
    current_direction_ids: Optional[List[str]] = None
    # --- CreatorReference（外部参考创作者档案 → Writer 创作指导）---
    # 空 → Writer 完全不读取、不注入任何参考创作指导。
    creator_reference_profile_id: Optional[str] = None
    creator_reference_version: Optional[int] = None
    # 采集预算档位：quick（候选 48 / 墙钟 300s / 选 12 篇）
    #                standard（候选 90 / 墙钟 400s / 选 20 篇）
    # ⚠️ 默认 standard —— 与既有 Direct 行为完全一致（存量任务不受影响）。
    crawl_depth: Literal["quick", "standard"] = Field(
        "standard",
        description="采集预算档位：quick 降本提速 / standard 完整采集",
    )


class DirectTaskClarifyRequest(BaseModel):
    clarification: str = Field(..., min_length=1)


class DirectTaskConfirmPlanRequest(BaseModel):
    """确认研究计划并启动采集；preview_id 可选，若传必须与任务绑定一致。"""

    preview_id: Optional[str] = None


class DirectResultSnapshot(BaseModel):
    count: int = 0
    research_status: Optional[str] = None
    research_message: Optional[str] = None
    sample_titles: List[str] = Field(default_factory=list)
    run_status: Optional[str] = None
    has_items: bool = False


class DirectEvidenceRefModel(BaseModel):
    note_index: int = 0
    note_id: str = ""
    note_title: str = ""
    quote: str = ""
    kind: str = "post_body"


class DirectFindingModel(BaseModel):
    content: str = ""
    strength: str = "single"
    evidence: List[DirectEvidenceRefModel] = Field(default_factory=list)
    supports: str = ""
    cannot_infer: str = ""


class DirectResearchSnapshotModel(BaseModel):
    narrative: str = ""
    findings: List[DirectFindingModel] = Field(default_factory=list)
    audience_signals: List[DirectFindingModel] = Field(default_factory=list)
    gaps: List[str] = Field(default_factory=list)
    material_count: int = 0
    materials_with_comment_text: int = 0
    source_run_id: str = ""
    source_task_id: str = ""
    user_feedback: str = ""
    # 阶段 A：机会引擎元数据（供恢复/调试；不影响选题对齐）
    engine: str = ""
    note_ids_used: List[str] = Field(default_factory=list)
    degraded: List[str] = Field(default_factory=list)
    observed_facts: List[str] = Field(default_factory=list)


class DirectAngleCandidateModel(BaseModel):
    angle_id: str = ""
    title: str = ""
    angle: str = ""
    why: str = ""
    evidence_note: str = ""
    caution: str = ""
    is_recommended: bool = False
    evidence: List[DirectEvidenceRefModel] = Field(default_factory=list)
    # 完整机会快照（Writer 前确认用）；额外字段宽松保留
    opportunity: Optional[Dict[str, Any]] = None


class DirectAngleSnapshotModel(BaseModel):
    angle_id: str = ""
    title: str = ""
    angle: str = ""
    why: str = ""
    evidence_note: str = ""
    caution: str = ""
    evidence: List[DirectEvidenceRefModel] = Field(default_factory=list)
    opportunity: Optional[Dict[str, Any]] = None
    writer_opportunity_block: str = ""
    source: str = "candidate"
    user_note: str = ""
    is_custom: bool = False


class DirectTaskRecord(BaseModel):
    task_id: str
    stage: DirectTaskStage
    subject: str = ""
    user_goal: str = ""
    content_angle: str = ""
    writing_constraints: str = ""
    creator_experience: str = ""
    allow_fictional_experience: bool = True
    account_id: Optional[str] = None
    # --- CreatorMemory（Stage 4 / P2）---
    # 默认 False：未开启则 Writer 完全不注入任何 CreatorMemory。
    use_creator_memory: bool = False
    # 内容方向 id（来自真实分析结果）；空 → 方向级经验不注入。
    current_direction_ids: List[str] = Field(default_factory=list)
    # --- CreatorReference（外部参考创作者档案 → Writer 创作指导）---
    # 空 → Writer 完全不读取、不注入任何参考创作指导。
    creator_reference_profile_id: Optional[str] = None
    creator_reference_version: Optional[int] = None
    # 采集预算档位（用户在「开始创作」页选；存量任务缺字段 → standard）
    crawl_depth: Literal["quick", "standard"] = "standard"
    preview_id: Optional[str] = None
    scope_fingerprint: Optional[str] = None
    run_id: Optional[str] = None
    research_brief: Optional[ResearchBrief] = None
    composed_query: str = ""
    effective_keywords: List[str] = Field(default_factory=list)
    clarifying_question: str = ""
    assistant_reply: str = ""
    agent_clarify_count: int = 0
    result_snapshot: Optional[DirectResultSnapshot] = None
    research_snapshot: Optional[DirectResearchSnapshotModel] = None
    angle_candidates: List[DirectAngleCandidateModel] = Field(default_factory=list)
    angle_snapshot: Optional[DirectAngleSnapshotModel] = None
    angle_confirmed_at: Optional[str] = None
    writer_status: Optional[str] = None
    writer_error: Optional[str] = None
    writer_completed_at: Optional[str] = None
    has_writer_result: bool = False
    experience_confirmation: Optional[Dict[str, Any]] = None
    delivery_diag_status: Optional[DeliveryDiagStatus] = Field(
        default=None,
        description=(
            "材料覆盖诊断用户可见状态：ok|gaps|conflict_unresolved|not_applicable|unavailable；"
            "不等于 writer_status，也不表示交付已兑现。"
        ),
    )
    critic_status: str = "none"
    critic_decision: Optional[str] = None
    has_critic_result: bool = False
    critic_updated_at: Optional[str] = None
    # 阶段 A：每次写稿一个 writer_run 摘要（追加式；权威数据在 writer_run 目录）
    writer_runs: List[Dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class DirectWriteRequest(BaseModel):
    audience: str = "大学生女性"
    # Direct 阶段二：避免默认「真实分享」污染表达策略；空=由策略与任务决定
    tone: str = ""
    topic_count: int = Field(1, ge=1, le=3)
    content_count_per_topic: int = Field(1, ge=1, le=3)
    force: bool = False
    enable_external_research: bool = Field(
        default=True,
        description=(
            "请求级外部研究开关。默认 True 保持现有生产行为；"
            "显式 False 时写稿路径不跑 Assessment/ReAct/外研材料装配。"
        ),
    )
    creator_experience: Optional[str] = Field(
        default=None,
        description="创作者明确提供的真实经历（可选）；有则 Writer 可写成亲身经历",
    )


class DirectWriteResponse(BaseModel):
    task: DirectTaskRecord
    writer_result: Optional[Dict[str, Any]] = None
    writer_status: Optional[str] = None
    writer_error: Optional[str] = None
    writer_input_trace: Optional[Dict[str, Any]] = None
    writer_completed_at: Optional[str] = None
    experience_confirmation: Optional[Dict[str, Any]] = None
    delivery_diag_status: Optional[DeliveryDiagStatus] = Field(
        default=None,
        description="与 task.delivery_diag_status 同源；便于写稿响应直接读取",
    )
    reused_existing: bool = False
    applied_actions: Optional[List[Dict[str, Any]]] = None


class DirectExperienceActionItem(BaseModel):
    sentence: str = Field(..., description="当前待确认列表中的原句")
    action: str = Field(
        ...,
        description="confirm=确认真实保留；edit=改写；delete=删除",
    )
    replacement: Optional[str] = Field(
        default=None,
        description="action=edit 时必填的新表达",
    )


class DirectExperienceActionsRequest(BaseModel):
    actions: List[DirectExperienceActionItem] = Field(default_factory=list)


class DirectCriticReviseRequest(BaseModel):
    audience: str = Field(
        "",
        description=(
            "目标受众；缺省留空表示未指定 —— 由服务端从 Writer 运行时入参"
            "（writer_input_trace.audience）取得。取不到时标记受众缺失，"
            "不填入默认值代替真实受众。"
        ),
    )
    tone: str = "真实分享"
    force: bool = Field(
        False,
        description="已有审稿结果时是否强制重跑（默认复用已存结果）",
    )


class DirectCriticResponse(BaseModel):
    task: DirectTaskRecord
    critic_status: str = "none"
    critic_decision: Optional[str] = None
    critic_result: Optional[Dict[str, Any]] = None
    critic_updated_at: Optional[str] = None
    writer_result: Optional[Dict[str, Any]] = None
    writer_result_pre_critic: Optional[Dict[str, Any]] = None
    experience_confirmation: Optional[Dict[str, Any]] = None
    reused_existing: bool = False
    mark: Optional[str] = None


class DirectResearchStatusResponse(BaseModel):
    task: DirectTaskRecord
    run_id: Optional[str] = None
    run_status: Optional[str] = None
    run_stage: Optional[str] = None
    run_error: Optional[str] = None
    progress: Optional[Dict[str, Any]] = None


class DirectNoteBrief(BaseModel):
    title: str = ""
    likes: int = 0
    comments: int = 0
    url: str = ""
    keyword_used: str = ""
    content_preview: str = ""


class DirectResearchResultResponse(BaseModel):
    task: DirectTaskRecord
    run_id: str
    count: int = 0
    result_snapshot: Optional[DirectResultSnapshot] = None
    notes_brief: List[DirectNoteBrief] = Field(default_factory=list)
    items_for_client: bool = False


class DirectAdjustAnglesRequest(BaseModel):
    feedback: str = Field(..., min_length=1)


class DirectConfirmAngleRequest(BaseModel):
    angle_id: Optional[str] = None
    custom_title: Optional[str] = None
    custom_angle: Optional[str] = None
    user_note: Optional[str] = None


class DirectInsightsResponse(BaseModel):
    task: DirectTaskRecord
    research_snapshot: Optional[DirectResearchSnapshotModel] = None
    angle_candidates: List[DirectAngleCandidateModel] = Field(default_factory=list)
    angle_snapshot: Optional[DirectAngleSnapshotModel] = None
    angle_confirmed_at: Optional[str] = None


# Forward refs used above SearchCrawl* / IntentAnalyze* / CrawlRun*
AgentRunRequest.model_rebuild()
SelectedOpportunityRef.model_rebuild()
SearchCrawlRequest.model_rebuild()
SearchCrawlResponse.model_rebuild()
IntentAnalyzeRequest.model_rebuild()
IntentAnalyzeResponse.model_rebuild()
CrawlRunCreateResponse.model_rebuild()
CrawlRunStatusResponse.model_rebuild()
CrawlPreviewResponse.model_rebuild()
CrawlRunCreateRequest.model_rebuild()
ResearchSessionRecord.model_rebuild()
MaterialChatResponse.model_rebuild()
CreationHandoffRecord.model_rebuild()
CreationHandoffResolveResponse.model_rebuild()
