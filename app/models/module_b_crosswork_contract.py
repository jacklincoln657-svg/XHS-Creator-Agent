"""跨作品观察的**输出字段契约**（STAGE12 P0）。

## 为什么有这个文件

STAGE12 的根因定位结论：

> LLM 输出字段名漂移 → Python 后处理严格字段名读取失败 → 合格观察被全部丢弃。

三次受控重跑中，2 次的 LLM 返回了**完整且合格的观察与反例**（RUN#2: 4 条 / RUN#3: 5 条），
但因为用了 `involved_note_ids` / `statement` / `type` 这类同义字段名，
被 `row.get("note_ids")` 等读取判为缺失而静默 `continue`，最终落入兜底分支。

反事实验证：仅把字段名映射为后处理期望的命名（不改任何证据规则），
RUN#2 → 4/4 通过，RUN#3 → 4/5 通过。**字段名是唯一变量。**

## 为什么用强类型子模型（而不是只改 Prompt）

`_CrossWorkLLMOut.observations` 原本是 `List[Dict[str, Any]]`，
Pydantic 生成的 `format_instructions` 对每条观察只声明 `"type": "object"`，
**对字段名零约束** —— 这是漂移的结构性根源。

本模块用 `extra="forbid"` 的强类型子模型，把字段契约写进 Schema，
使 `format_instructions` 能明确列出每个字段，并拒绝未定义字段。

## 设计原则

1. **不改变任何证据筛选逻辑** —— 字段名一致后，原有的
   `note_ids < 2` 拒收、`kind == "fact"` 无证据拒收、证据 excerpt 核验
   全部照旧生效。
2. **不降低质量标准** —— RUN#3 中只有 1 个 note_id 的观察仍应被合理拒绝。
3. **别名不静默兼容** —— 未知字段直接解析失败并留下可归因的错误信息，
   避免掩盖未来的新漂移（对比：证据层 `verify_raw_evidence` 有别名兼容，
   正因如此漂移只发生在观察层）。
"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

# --- STAGE18C B 方案：结构覆盖（claims ↔ evidence 引用）---

#: claim 的评价立场。**描述 claim 的立场，不是证据在观察中的角色。**
#:
#: 反例不一定是 negative，支持证据也不一定是 positive —— 两者不可混为一谈。
ClaimPolarity = Literal["positive", "negative", "neutral"]


class ClaimItem(BaseModel):
    """单条原子子主张（STAGE18C B 方案）。

    `evidence_refs` 只存**引用 id 数组**，不复制证据正文。
    引用指向**本观察内** evidence 的 `evidence_id`。
    """

    model_config = ConfigDict(extra="forbid")

    text: str = Field(
        description="单条可独立证伪的原子子主张；不得包含多个并列断言"
    )
    evidence_refs: List[str] = Field(
        default_factory=list,
        description=(
            "本条主张所引用的 evidence_id 列表；"
            "只能引用本条观察内 supporting_evidence / counter_evidence 中的 id"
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


class CrossWorkEvidenceItem(BaseModel):
    """单条证据（supporting_evidence / counter_evidence 的元素）。

    字段名与 `app.services.module_b_evidence.verify_raw_evidence`
    实际读取的一致：note_id / kind / comment_id / excerpt。

    STAGE18C B 方案新增 `evidence_id`：
      - 由**模型生成**（后处理生成的 id 模型无从引用）
      - 同一分析结果内唯一
      - 不是永久数据库 ID，只在当前分析结果的作用域内稳定
      - 后处理过滤证据后**不得重新编号**
    """

    model_config = ConfigDict(extra="forbid")

    evidence_id: Optional[str] = Field(
        default=None,
        description=(
            "本条证据在当前观察内的唯一标识（由模型生成，如 ev_01）。"
            "同一观察内不得重复；不得为空。"
            "**可选**：缺失时不拒绝整条观察（STAGE12 教训：字段漂移不得导致观察被丢弃），"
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
        description="当 kind=comment 时可选的评论 id；kind=body 时必须为 null",
    )


class CrossWorkObservationItem(BaseModel):
    """单条跨作品观察。

    字段名与 `app.services.module_b_analysis_service._run_cross_work_llm_with_observation`
    的后处理读取严格一一对应：`note_ids` / `observation` / `kind` /
    `supporting_evidence` / `counter_evidence` /
    `sample_and_fetch_limits` / `conclusion_boundary`。

    `extra="forbid"`：任何未定义字段（如 `involved_note_ids`、`statement`、
    `type`、`observation_id`）都会导致解析失败，从而**不再静默丢失观察**。

    STAGE18C B 方案新增 `claims`：把论断拆成原子子主张，
    每条子主张显式引用证据 id，使「子主张 ↔ 证据」的**结构覆盖**可被确定性检查。
    """

    model_config = ConfigDict(extra="forbid")

    note_ids: List[str] = Field(
        description="本条观察涉及的作品 note_id 列表，必须逐字来自输入材料"
    )
    observation: str = Field(
        description="跨作品观察正文；必须说明涉及多篇作品，不得只复述单篇"
    )
    kind: Literal["fact", "observation", "hypothesis"] = Field(
        default="observation",
        description=(
            "fact=可核验事实（必须有支持证据，否则会被丢弃）；"
            "observation=观察；hypothesis=假设"
        ),
    )
    supporting_evidence: List[CrossWorkEvidenceItem] = Field(
        default_factory=list,
        description="支持本条观察的证据；每条 excerpt 必须是材料原文",
    )
    counter_evidence: List[CrossWorkEvidenceItem] = Field(
        default_factory=list,
        description="反例证据；没有反例就给空数组，不要省略该字段",
    )
    claims: List[ClaimItem] = Field(
        default_factory=list,
        description=(
            "本条观察的原子子主张列表；每条必须给出 evidence_refs。"
            "论断中若有多个并列断言，必须各自成为一条 claim，"
            "且各自引用对应证据"
        ),
    )
    sample_and_fetch_limits: str = Field(
        default="基于本 Dataset 已采集评论，可能被上限截断。",
        description="样本与采集上限限制说明",
    )
    conclusion_boundary: str = Field(
        default="外部测试语料上的有限观察，不能当作自有账号已验证规律。",
        description="结论边界说明；不得把相关性说成因果",
    )
