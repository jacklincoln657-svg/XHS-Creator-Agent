"""自有账号表现 Dataset 模型（与 CreatorReference / Agent 管线隔离）。"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app.models.module_b_analysis import SingleNoteCommentAnalysis

FetchStatus = Literal[
    "pending",
    "success",
    "failed",
    "skipped",
    "partial",
    "not_attempted",
]
MatchStatus = Literal[
    "MATCHED",
    "UNMATCHED",
    "PUBLIC_ONLY",
    "CREATOR_ONLY",
    "AMBIGUOUS",
]
MetricPresence = Literal["present", "missing", "unavailable"]
AccountRole = Literal["own", "external_public", "demo_account", "simulated"]
# creator_backend=用户声明的后台导出；public_engagement=公开互动；
# synthetic=模拟/夹具；missing=无值（与 presence 互补，便于报告层判断）
MetricClass = Literal[
    "creator_backend", "public_engagement", "synthetic", "missing"
]
# 指标单位：ratio=0-1 比例；percent=百分数数值；count=计数；seconds=秒
MetricUnit = Literal["ratio", "percent", "count", "seconds", "unknown"]


class SourcedMetric(BaseModel):
    name: str
    value: Optional[float] = None
    value_raw: Optional[str] = None
    source: str
    read_at: str = ""
    presence: MetricPresence = "present"
    stat_window: Optional[str] = None
    notes: str = ""
    metric_class: MetricClass = "public_engagement"
    # 同一 import_batch_id 幂等：再次确认导入时跳过已写入批次
    import_batch_id: Optional[str] = None
    unit: MetricUnit = "count"
    # 环比等变化率：允许负值，不受"非负"校验约束
    is_change_rate: bool = False


class AccountPeriodStat(BaseModel):
    """账号周期大盘指标（不拆到单篇作品）。"""

    period_start: Optional[str] = None
    period_end: Optional[str] = None
    metric_name: str
    value: Optional[float] = None
    value_raw: Optional[str] = None
    unit: MetricUnit = "count"
    display_unit: str = ""
    change_rate: Optional[float] = None
    change_rate_raw: Optional[str] = None
    source: str = ""
    read_at: str = ""
    export_batch_id: Optional[str] = None
    metric_class: MetricClass = "creator_backend"
    notes: str = ""


class FollowerStatPoint(BaseModel):
    """粉丝数据：时间序列点或周期快照。"""

    date: Optional[str] = None
    metric_name: str
    value: Optional[float] = None
    value_raw: Optional[str] = None
    unit: MetricUnit = "count"
    display_unit: str = ""
    change_rate: Optional[float] = None
    source: str = ""
    read_at: str = ""
    export_batch_id: Optional[str] = None
    metric_class: MetricClass = "creator_backend"
    kind: Literal["timeseries", "snapshot"] = "timeseries"
    notes: str = ""


class DemoAccountIdentity(BaseModel):
    """演示账号身份（大 V 公开语料）。必须保留原始公开来源与账号标识。"""

    display_name: str = ""
    homepage_url: str = ""
    account_user_id: str = ""
    data_origin: str = "public_web"
    provenance_note: str = (
        "公开抓取的他人账号作品与评论；非登录用户自有作品，非创作者后台导出数据。"
    )


class SimulatedCreatorIdentity(BaseModel):
    """模拟创作者身份（内部模拟环境）。

    与 `DemoAccountIdentity` 的区别：
    - `demo_account`：**演示用**隔离语料，不写入长期记忆；
    - `simulated`：**独立模拟身份**，拥有自己的 owner_account_key 命名空间
      （`sim_*`），可跑通 Module B 全链路并沉淀独立的 CreatorMemory。

    `source_platform_user_id` 指向**原型账号**（真实公开账号）的平台 UID。
    本 Dataset **不代表**对该账号的拥有权或绑定关系；原型账号是他人公开账号。
    """

    # 内部模拟创作者 ID（无前缀，便于人工阅读）
    sim_creator_id: str = ""
    # 模拟身份对外显示名（通常与原型昵称一致，但为独立身份）
    display_name: str = ""
    # 原型账号的平台 UID（真实公开账号）
    source_platform_user_id: str = ""
    # 原型账号主页 URL
    source_homepage_url: str = ""
    # 模拟身份的账号 UID（= owner_account_key = sim_{sim_creator_id}）
    account_user_id: str = ""
    data_origin: str = "derived_from_public_prototype"
    provenance_note: str = (
        "模拟身份：内容派生自公开原型账号的公开作品与评论；"
        "本身份为独立模拟账号，不代表用户自有账号，不构成任何真实账号绑定关系。"
    )


class SingleAnalysisCacheEntry(BaseModel):
    """单篇分析结果缓存项：内容指纹 + 分析版本 → 可复用结果。

    键为 Dataset 内部稳定 work_uid（内容派生，不依赖外部 note_id）。
    """

    # Dataset 内部稳定标识（内容派生；不依赖外部 note_id 是否存在）
    work_uid: str = ""
    note_id: str = ""
    # sha256(规范化 JSON)：正文或评论变化即失效
    content_fingerprint: str = ""
    # 分析逻辑版本 + prompt 内容哈希 + 输出 Schema 版本
    analysis_version: str = ""
    analyzed_at: str = ""
    comments_used: int = 0
    comments_fetched: int = 0
    single_note: Optional[SingleNoteCommentAnalysis] = None


class DatasetImportMeta(BaseModel):
    """CSV 导入元信息；不声称已验证官方导出格式。"""

    preview_id: str = ""
    file_name: str = ""
    mapping_profile: str = "expected_creator_export_v1"
    declared_origin: Literal[
        "synthetic", "creator_export_unverified", "creator_export"
    ] = "synthetic"
    metrics_are_synthetic: bool = True
    row_count: int = 0
    matched_count: int = 0
    ambiguous_count: int = 0
    unmatched_count: int = 0
    appended_metric_count: int = 0
    skipped_duplicate_batch: bool = False
    last_import_batch_id: str = ""
    notes: str = (
        "字段映射为可调整适配层；未拿到真实后台文件前不得宣称官方格式兼容已验证。"
        "CSV 仅承载表现指标；正文/评论来自已有 own Dataset。"
    )


class MetricImportOrphan(BaseModel):
    """未能确定匹配到已有作品的 CSV 指标行（保留，不强行合并）。"""

    row_index: int
    match_status: Literal["AMBIGUOUS", "UNMATCHED", "CREATOR_ONLY"] = "UNMATCHED"
    match_method: Optional[str] = None
    candidate_note_ids: List[str] = Field(default_factory=list)
    reason: str = ""
    note_id_hint: Optional[str] = None
    title: Optional[str] = None
    public_url: Optional[str] = None
    published_at: Optional[str] = None
    metrics: List[SourcedMetric] = Field(default_factory=list)
    import_batch_id: str = ""


class OwnCommentRecord(BaseModel):
    note_id: str
    comment_id: Optional[str] = None
    author: Optional[str] = None
    author_id: Optional[str] = None
    text: str = ""
    likes: Optional[int] = None
    time_text: Optional[str] = None
    is_reply: bool = False
    source: str = "opencli_comments"
    fetched_at: str = ""
    attribution_ok: bool = True
    attribution_notes: str = ""


class OwnWorkRecord(BaseModel):
    note_id: str
    public_url: Optional[str] = None
    title: Optional[str] = None
    published_at: Optional[str] = None
    content: Optional[str] = None
    author: Optional[str] = None
    # 真实导出字段：图文 / 视频
    content_type: Optional[str] = None
    match_status: MatchStatus = "UNMATCHED"
    match_method: Optional[str] = None  # note_id | public_url | None
    body_status: FetchStatus = "not_attempted"
    body_error: Optional[str] = None
    body_fetched_at: Optional[str] = None
    comments_status: FetchStatus = "not_attempted"
    comments_error: Optional[str] = None
    comments_fetched_at: Optional[str] = None
    comments_count_fetched: int = 0
    comments: List[OwnCommentRecord] = Field(default_factory=list)
    metrics: List[SourcedMetric] = Field(default_factory=list)
    sources_seen: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)


class SourceRunResult(BaseModel):
    source: str
    status: FetchStatus = "not_attempted"
    item_count: int = 0
    error: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    detail: Dict[str, Any] = Field(default_factory=dict)


class CorpusGateResult(BaseModel):
    passed_for_cross_work: bool = False
    body_readable: int = 0
    comments_attributed: int = 0
    theme_comparable: bool = False
    theme_notes: str = ""
    reasons: List[str] = Field(default_factory=list)
    allow_single_note_only: bool = True
    # --- 阶段 2 底座新增（全部可选，向后兼容）---
    # ready=可做跨作品综合；thin_data=样本偏薄但可做；blocked=样本不足
    capability: Literal["ready", "thin_data", "blocked"] = "blocked"
    capability_reason: str = ""
    # 主题聚类（仅辅助分组，不作准入条件）
    topic_groups: List[List[str]] = Field(default_factory=list)
    # 该账号是否覆盖多个内容方向（报告特征，非阻塞项）
    multi_direction: bool = False
    # 领域无关的主题相似度：正文两两平均相似度（0-1）
    topic_similarity: float = 0.0
    # 去重后仍互不相同的作品数（正文近似重复会被合并计数）
    distinct_topic_works: int = 0
    # 参与可比性判定的作品数
    comparable_sample_size: int = 0


class AccountPerformanceDataset(BaseModel):
    dataset_id: str
    run_id: str
    account_user_id: str
    account_role: AccountRole = "own"
    display_label: str = ""  # 如「外部测试语料」
    homepage_url: str
    homepage_url_input: str = ""
    whoami: Optional[str] = None
    status: Literal["running", "completed", "failed", "partial"] = "running"
    created_at: str = ""
    updated_at: str = ""
    max_notes: int = 5
    comment_limit: int = 20
    works: List[OwnWorkRecord] = Field(default_factory=list)
    source_results: List[SourceRunResult] = Field(default_factory=list)
    match_summary: Dict[str, int] = Field(default_factory=dict)
    known_limits: List[str] = Field(default_factory=list)
    corpus_gate: Optional[CorpusGateResult] = None
    error: Optional[str] = None
    import_meta: Optional[DatasetImportMeta] = None
    # 未能确定匹配的指标行（歧义/未匹配）；不丢弃
    metric_import_orphans: List[MetricImportOrphan] = Field(default_factory=list)
    # 账号周期大盘（来自账号级报表，不拆到单篇作品）
    account_period_stats: List[AccountPeriodStat] = Field(default_factory=list)
    # 粉丝数据（时间序列 / 快照）
    follower_stats: List[FollowerStatPoint] = Field(default_factory=list)
    # 演示账号身份（仅 account_role=demo_account 使用）
    demo_identity: Optional[DemoAccountIdentity] = None
    # 模拟创作者身份（仅 account_role=simulated 使用）
    simulated_identity: Optional[SimulatedCreatorIdentity] = None
    # 单篇分析结果缓存（阶段 2 复用机制）：work_uid → 缓存项
    single_analysis_cache: Dict[str, SingleAnalysisCacheEntry] = Field(
        default_factory=dict
    )
    # 报告层能力：仅 creator_backend 且 presence=present 时可为 True
    performance_comparison_available: bool = False
    analysis_capability_notes: List[str] = Field(default_factory=list)


class OwnAccountBuildRequest(BaseModel):
    homepage_url: str
    account_role: AccountRole = "own"
    max_notes: int = Field(10, ge=1, le=10)
    comment_limit: int = Field(80, ge=0, le=80)
    fetch_body: bool = True
    fetch_comments: bool = True
    fetch_creator_detail: bool = False
    wall_budget_sec: float = Field(900.0, ge=60.0, le=1800.0)
    # 只采集纯文字（图文）作品，跳过视频作品。
    # 视频作品的正文仅为一句话简介（实测 ~120 字），真实内容在视频里，
    # 当前采集链路拿不到视频本体 → 在名额有限时信息密度显著低于图文。
    # 默认关闭（保持既有行为不变）；开启后会自动放大主页拉取窗口再筛。
    only_text_notes: bool = False


class OwnAccountDatasetListResponse(BaseModel):
    datasets: List[Dict[str, Any]] = Field(default_factory=list)
