"""选题研究主题综合的**输出字段契约**（S2，模块 C 改造 MVP 1）。

## 为什么独立于 Module B

Module B 的 `app/models/module_b_crosswork_contract.py`（STAGE18C B 方案）带有
**跨作品业务语义**，对选题研究不适用：

| Module B 契约 | 选题研究为何不能用 |
|---|---|
| `note_ids` 描述「至少 2 个」 | 单篇材料也构成有效发现 |
| `observation` 要求「必须说明涉及多篇作品」 | 单篇时不得表述为跨帖共性 |
| `conclusion_boundary` 默认值「外部测试语料上的有限观察，不能当作自有账号已验证规律」 | 选题研究用的是**第三方笔记材料**，不是自有账号语料 |
| 无 `title` / `why` 字段 | 选题研究的交付单元必须能回答「发现了什么/为什么/主题名」 |

因此本模块定义**选题研究专用契约**，与 Module B 完全隔离。

## 设计原则（继承 STAGE12 教训）

1. **`extra="forbid"`** —— 任何未定义字段导致解析失败，**不再静默丢弃发现**。
   这是 STAGE12 血泪教训：LLM 字段名漂移（`involved_note_ids` / `statement` / `type`）
   导致合格观察被全部丢弃，根因是 `List[Dict[str, Any]]` 对字段名零约束。

2. **只定义选题研究真正需要的字段** —— 不复制 Module B 的全部字段。
   `CrossWorkObservation` 的 `sample_and_fetch_limits` / `kind` 等业务字段
   在选题研究侧由后端规则生成，不交给 LLM 自由填写。

3. **数量语义不做跨作品假设** —— `note_ids` 允许 1 个；
   单篇材料不得推广为共性，由**后端**生成 `scope_hint` 提示，不靠 Prompt 自觉。

4. **`title` / `why` 显式建模** —— 二者都是交付单元的必答项，
   放在契约里强制模型产出，避免后端从长文本里猜。
"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

#: claim 的评价立场。**描述 claim 的立场，不是证据在观察中的角色。**
#:
#: 反例不一定是 negative，支持证据也不一定是 positive —— 两者不可混为一谈。
#: 语义与 Module B 的 `ClaimPolarity` 一致，此处独立定义以避免契约耦合。
ClaimPolarity = Literal["positive", "negative", "neutral"]

#: 发现种类。
#:
#: 与 Module B 一致：`fact` 必须有可核验支持证据，否则后处理丢弃。
FindingKind = Literal["fact", "observation", "hypothesis"]


class ResearchClaimItem(BaseModel):
    """单条原子子主张。

    `evidence_refs` 只存**引用 id 数组**，不复制证据正文。
    引用指向**本条发现内** evidence 的 `evidence_id`。
    """

    model_config = ConfigDict(extra="forbid")

    text: str = Field(
        description="单条可独立证伪的原子子主张；不得包含多个并列断言"
    )
    evidence_refs: List[str] = Field(
        default_factory=list,
        description=(
            "本条主张所引用的 evidence_id 列表；"
            "只能引用本条发现内 supporting_evidence / counter_evidence 中的 id"
        ),
    )
    polarity: ClaimPolarity = Field(
        default="neutral",
        description=(
            "本条主张的评价立场：positive=正面/认可侧，negative=负面/质疑侧，"
            "neutral=中性描述或读者请求/追问。"
            "注意：这是主张的立场，与该主张引用的是 supporting 还是 counter 证据无关。"
        ),
    )


class ResearchSynthesisEvidenceItem(BaseModel):
    """单条证据（supporting_evidence / counter_evidence 的元素）。

    字段名与 `app.services.module_b_evidence.verify_raw_evidence`
    实际读取的一致：note_id / kind / comment_id / excerpt。

    `evidence_id` 由**模型生成**（后处理生成的 id 模型无从引用），
    同一发现内唯一。后处理过滤证据后**不得重新编号**。
    """

    model_config = ConfigDict(extra="forbid")

    evidence_id: Optional[str] = Field(
        default=None,
        description=(
            "本条证据在当前发现内的唯一标识（由模型生成，如 ev_01）。"
            "同一发现内不得重复；不得为空。"
            "**可选**：缺失时不拒绝整条发现（STAGE12 教训：字段漂移不得导致发现被丢弃），"
            "但 claims 的引用将无法解析，由后处理记入可追踪的失败原因"
        ),
    )
    note_id: str = Field(
        description="证据所属的 note_id，必须逐字来自输入材料，禁止编造或改写"
    )
    kind: Literal["body", "comment"] = Field(
        description="证据来源类型：body=作品正文片段，comment=评论片段"
    )
    excerpt: str = Field(
        description="材料中的原文片段，禁止改写、概括或拼接"
    )
    comment_id: Optional[str] = Field(
        default=None,
        description=(
            "当 kind=comment 时可选；kind=body 时必须为 null。"
            "选题研究的采集层未保留真实评论 ID，模型通常给 null —— "
            "**不得**编造 ID"
        ),
    )


class ResearchSynthesisFinding(BaseModel):
    """单条研究发现（LLM 侧输出）。

    与交付契约 `app.models.schemas.ResearchFinding` 的关系：
    本类是**模型输出契约**，后端会在映射层转换并**重算全部计数**、
    **重新生成置信措辞与下一步建议**。

    字段对照：

    | 本类 | → `ResearchFinding` | 说明 |
    |---|---|---|
    | `title` | `title` | 后端做清理与长度校验，必要时用 `observation` 首句兜底 |
    | `observation` | `finding` | 「发现了什么」 |
    | `why` | `why` | 「为什么得出这个结论」，说明证据如何支持发现 |
    | `supporting_evidence` + `counter_evidence` | `evidence` | 后端合并并按契约去重 |
    | `claims` | — | 仅用于结构覆盖校验，不直接交付 |
    | — | `note_count` 等 | **后端从 evidence 重算**，绝不采信模型 |
    | — | `confidence_phrase` / `next_actions` | **后端按规则生成** |
    """

    model_config = ConfigDict(extra="forbid")

    title: str = Field(
        default="",
        description=(
            "本发现的短主题名（建议 6–16 字）。"
            "必须是领域讨论方向的名词短语，不得写成账号运营建议"
        ),
    )
    observation: str = Field(
        default="",
        description=(
            "发现了什么：领域讨论中出现了什么值得创作者关注的方向。"
            "单篇材料时只描述该篇内的讨论，**不得**表述为跨帖共性或领域普遍规律"
        ),
    )
    why: str = Field(
        default="",
        description=(
            "为什么得出这个结论：说明支持材料如何支撑该发现。"
            "必须指向具体材料，不得写「经分析得出」这类空话"
        ),
    )
    kind: FindingKind = Field(
        default="observation",
        description=(
            "fact=可核验事实（必须有支持证据，否则会被丢弃）；"
            "observation=观察；hypothesis=假设"
        ),
    )
    note_ids: List[str] = Field(
        default_factory=list,
        description=(
            "本发现涉及的作品 note_id 列表，必须逐字来自输入材料。"
            "**允许 1 个**（单篇材料也构成有效发现）"
        ),
    )
    supporting_evidence: List[ResearchSynthesisEvidenceItem] = Field(
        default_factory=list,
        description="支持证据；没有就给空数组",
    )
    counter_evidence: List[ResearchSynthesisEvidenceItem] = Field(
        default_factory=list,
        description="反例证据；没有反例就给空数组，不要省略该字段",
    )
    claims: List[ResearchClaimItem] = Field(
        default_factory=list,
        description=(
            "本发现的原子子主张列表；每条必须给出 evidence_refs。"
            "论断中若有多个并列断言，必须各自成为一条 claim，"
            "且各自引用对应证据"
        ),
    )
    limitations: str = Field(
        default="",
        description=(
            "本发现自身的局限：材料范围、覆盖不足、无法验证之处等。"
            "不得为空字符串伪装成无局限"
        ),
    )


class ResearchSynthesisOut(BaseModel):
    """综合 LLM 的顶层输出。"""

    model_config = ConfigDict(extra="forbid")

    findings: List[ResearchSynthesisFinding] = Field(
        default_factory=list,
        description="发现列表；数量由后端上限控制，模型不得自行超量输出"
    )
    summary: str = Field(
        default="",
        description=(
            "本轮研究的总体概括。"
            "**必须**是领域讨论发现，不得写成账号运营建议"
        ),
    )
    insufficient_reason: str = Field(
        default="",
        description=(
            "仅在确实无法形成任何发现时填非空内容。"
            "为空字符串表示正常产出"
        ),
    )


__all__ = [
    "ClaimPolarity",
    "FindingKind",
    "ResearchClaimItem",
    "ResearchSynthesisEvidenceItem",
    "ResearchSynthesisFinding",
    "ResearchSynthesisOut",
]
