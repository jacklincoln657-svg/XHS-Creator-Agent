"""选题研究的主题综合（S2，模块 C 改造 MVP 1）。

## 本模块做什么

三层结构（plan D-2）：

```
NoteBundle[] ──适配层──→ 综合器输入 ──轻量综合器──→ 发现模型输出 ──映射层──→ ResearchFinding[]
   (F7 数据模型)          (新构造)      (自建)                        (新写)
```

## 与 Module B 的边界（必须严格遵守）

| 维度 | Module B runner | 本模块 |
|---|---|---|
| 观察的最小笔记数 | **≥2**（跨作品语义） | **≥1**（单篇里的讨论方向也是有效发现） |
| 语料门槛 | corpus gate（自有账号） | 无 —— 用本模块自己的材料可用性判断 |
| 观察模型 | `CrossWorkObservation` | `ResearchSynthesisFinding`（独立契约） |

**复用的是底层校验机制，不是业务流程**：
- ✅ 复用 `verify_raw_evidence` / `verify_evidence_list` / `locate_excerpt_across_works`
  / `verify_claim_coverage` / `classify_claims_coverage`
- ❌ 不复用 `_run_cross_work_llm_with_observation`（内含 `note_ids < 2` 拒收与自有账号语义）
- ❌ 不修改 Module B 任何文件

## `attribution_ok` 的处置（关键边界，不可放松）

`module_b_evidence.locate_comment` 只把 `attribution_ok=True` 的评论纳入候选。
选题研究的采集层**没有**归属校验标记，因此适配层在**内存中**构造
`OwnCommentRecord(attribution_ok=True)`，**仅用于通过该候选过滤**。

这**不代表**评论归属已验证：

- ❌ 该值**不持久化**（不落盘、不进 `research_topics`、不进任何返回结构）
- ❌ 该值**不进 Prompt**（材料块只给评论文本）
- ❌ 该值**不进最终证据**（`ResearchEvidenceRef` 无此字段）
- ✅ `ResearchScope.evidence_attribution_verified` **恒为 `false`**

`ResearchEvidenceRef.verified=True` 的唯一含义是**摘录通过唯一匹配**。

## 去重顺序（不可颠倒）

原始 `comments_raw` **不得**在唯一摘录匹配之前去重 —— 去重会让原本多义的摘录
变成唯一命中，等于绕过「多义即拒收」的闸门。

正确顺序：
1. 原始评论**全部**进入候选池
2. 摘录唯一匹配（`locate_comment` 0 或多义 → 拒收）
3. 证据通过校验后，才按契约去重（`note_id + kind + comment_id + 归一化 excerpt`）
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.models.module_b_analysis import (
    EvidenceRef,
    SingleNoteCommentAnalysis,
)
from app.models.own_account import OwnCommentRecord, OwnWorkRecord
from app.models.research_synthesis_contract import (
    ResearchSynthesisFinding,
    ResearchSynthesisOut,
)
from app.models.schemas import (
    CommentAnalysisSnapshot,
    NoteBundle,
    ResearchEvidenceRef,
    ResearchFinding,
    ResearchScope,
    ResearchTopicsResult,
)
from app.services.module_b_claims_coverage import classify_claims_coverage
from app.services.module_b_evidence import (
    locate_excerpt_across_works,
    normalize_text,
    verify_claim_coverage,
    verify_evidence_list,
)

# ── 常量 ────────────────────────────────────────────────────────────────────

#: 单条证据摘录的最大长度（与 Module B 的证据截断口径对齐）。
_MAX_EXCERPT = 180

#: `title` 的最大长度（后端做长度校验与清理）。
_MAX_TITLE_LEN = 40

#: `title` 的目标长度区间（仅用于提示，不做截断依据）。
_TITLE_TARGET = (4, 24)

#: 材料块中**每篇笔记**提供给综合器的评论原文条数上限（成本控制）。
#:
#: ⚠️ 这与「历史评论分析快照的分析范围」是**两个不同的量**（审查 J-2）：
#: 模型看到的只是示例，不是全貌。材料块必须同时给出两者并说明区别。
#: ⚠️ 常量本体在中立模块 `material_limits`（与 Module B 材料块同口径），此处只引用。
from app.services.research.material_limits import (
    MATERIAL_BODY_MAX_CHARS,
    MATERIAL_COMMENTS_SHOWN_MAX,
)

#: 兼容别名：既有调用方（`tools/insight_real_baseline.py`、`insight_materials_block`）
#: 仍按此名引用 ⇒ 保留名字，值来自中立模块，不另存一份数字。
_MAX_COMMENTS_SHOWN = MATERIAL_COMMENTS_SHOWN_MAX


# ── 适配层 ──────────────────────────────────────────────────────────────────


def bundle_to_work(bundle: NoteBundle) -> OwnWorkRecord:
    """`NoteBundle` → `OwnWorkRecord`（仅供证据校验函数消费）。

    ⚠️ **返回对象只存在于内存中**，不落盘、不进任何持久化产出。
    其中 `OwnCommentRecord.attribution_ok=True` 是**适配层临时兼容标志**，
    仅用于通过 `locate_comment` 的候选过滤，**不代表评论归属已验证**。

    字段映射：

    | Module B | 选题研究 NoteBundle |
    |---|---|
    | `content` | `raw_content` |
    | `body_status` | 由 `raw_content` 是否非空白合成 |
    | `title` | `title` |
    | `author` | `author`（⭐ 模块 C · P2 · 2.8 补：**来源独立性披露**的数据源） |
    | `comments` | `comments_raw`（字符串 → 记录，**不预先去重**） |
    | `comment_id` | `None`（采集层未保留真实 ID） |
    | `attribution_ok` | `True`（**临时兼容标志**） |

    `body_status` 语义：正文为空 → `"failed"`，让 `verify_raw_evidence`
    拒绝该篇的正文证据（与 Module B「正文未成功采集」的语义一致）。

    ### ⚠️ `author` 映射（模块 C · P2 · 2.8）

    此前**漏映射** ⇒ `OwnWorkRecord.author` 恒为空 ⇒
    洞察报告的「去重作者数」恒为 0 ⇒ **作者数披露形同虚设**。

    ⚠️ 该映射是**中性字段搬运**（不涉及任何判定逻辑）⇒
    创作路径行为**不变**（创作侧不读 `author`）。
    """
    raw = (bundle.raw_content or "").strip()
    body_status = "success" if raw else "failed"
    return OwnWorkRecord(
        note_id=bundle.note_id,
        title=bundle.title or None,
        # ⚠️ 模块 C · P2 · 2.8：补上作者映射（来源独立性披露）。
        # ⚠️ 缺值 ⇒ 空串（**不推断**作者名）。
        author=(getattr(bundle, "author", "") or "").strip() or None,
        content=bundle.raw_content or "",
        body_status=body_status,  # type: ignore[arg-type]
        comments_status="success" if bundle.comments_raw else "not_attempted",
        comments=bundle_to_comments(bundle),
        comments_count_fetched=len(bundle.comments_raw or []),
    )


def bundle_to_comments(bundle: NoteBundle) -> List[OwnCommentRecord]:
    """`comments_raw`（纯字符串列表）→ `OwnCommentRecord` 列表。

    ⚠️ **不做任何去重**。原始评论全部进入候选池；唯一摘录匹配阶段
    自行处理多义（`locate_comment` 命中数 >1 → 拒收）。

    去重若在此处发生，会把「同一文本出现多次」的多义场景变成唯一命中，
    等于绕过「多义即拒收」闸门 —— 这是被明令禁止的顺序错误。

    `comment_id` 一律为 `None`：采集层未保留真实评论 ID，
    `ResearchScope.comment_id_available` 恒为 `false`。
    """
    out: List[OwnCommentRecord] = []
    for text in bundle.comments_raw or []:
        cleaned = (text or "").strip()
        if not cleaned:
            continue
        out.append(
            OwnCommentRecord(
                note_id=bundle.note_id,
                comment_id=None,
                text=cleaned,
                # ⚠️ 适配层临时兼容标志 —— 仅用于通过候选过滤，
                #    不代表归属已验证，且不会离开内存。
                attribution_ok=True,
            )
        )
    return out


def snapshot_to_single(bundle: NoteBundle) -> SingleNoteCommentAnalysis:
    """`CommentAnalysisSnapshot` → `SingleNoteCommentAnalysis`（Module B 语义字段）。

    映射说明：

    | Module B 字段 | Snapshot 来源 | 备注 |
    |---|---|---|
    | `discussion_topic` | `discussion_topic` | 同名直取 |
    | `agreement` | `consensus` | ⚠️ 语义近似，非同名 |
    | `disagreement` | `controversy` | ⚠️ 语义近似 |
    | `audience_dislikes` | `audience_dislikes` | 同名直取 |
    | `core_viewpoints_text` | `core_viewpoints` | 拼接 |
    | `questions` | — | Snapshot 无独立提问维度 → **留空，不冒充** |
    | `sample_comments` | `golden_quotes` + `golden_quote_sources` | 按位置索引回查原文 |
    | `comments_used` | **无法精确恢复**（见下） | 诚实下界 |

    ### `comments_used` 的语义（重要）

    Module B 的 `comments_used = min(len(attributed), max_comments_for_llm)`，
    含义是**实际送进 LLM 的评论条数**。

    但 `CommentAnalysisSnapshot` **不持久化该值** —— `analyze_comments`
    拿到截断后的 `texts`（上限 50）却没写进快照。因此复用已有快照时，
    **真实参与分析的数量无法精确恢复**，只有下界可推：

    - 下界 = `max(golden_quote_sources) + 1`（引文位置下标最大值 +1，**0 起**）
    - 下界 = `max(consensus_claims[*].source_indices) + 1`（同样 **0 起**）

    本函数取这两个下界的最大值，**绝不**用「可用评论总量」冒充实际分析数量。

    ⚠️ **索引有效性自校验**（审查 J-1）：快照自身不携带「索引必须有效」的约束，
    因此 `estimate_analyzed_comment_count` 会用「可用评论数」与硬上限 50
    做上界校验 —— 越界索引一律忽略，不会把下界抬高。
    """
    snap = bundle.comment_snapshot
    if snap is None:
        return SingleNoteCommentAnalysis(
            note_id=bundle.note_id,
            title=bundle.title or None,
            status="skipped",
            skip_reason="no_comment_snapshot",
            comments_used=0,
            comments_fetched=len(bundle.comments_raw or []),
        )

    used = estimate_analyzed_comment_count(
        snap, available_comments=len(bundle.comments_raw or [])
    )

    return SingleNoteCommentAnalysis(
        note_id=bundle.note_id,
        title=bundle.title or None,
        status="success",
        comments_used=used,
        comments_fetched=len(bundle.comments_raw or []),
        truncated_hint="复用已有评论快照；实际参与分析的评论条数只能推得下界。",
        discussion_topic=snap.discussion_topic or "",
        agreement=snap.consensus or "",
        disagreement=snap.controversy or "",
        audience_dislikes=snap.audience_dislikes or "",
        # Snapshot 无独立「提问」维度 —— 不冒充，与 Module B 保持一致。
        questions="",
        core_viewpoints_text="；".join(
            c for c in (snap.core_viewpoints or []) if c and "无有效信息" not in c
        ),
        sample_comments=_snapshot_sample_comments(bundle, snap),
        raw_snapshot=snap.model_dump(mode="json"),
    )


#: `analyze_comments` 的评论条数硬上限。
#:
#: `comment_analyzer._normalize_comments` 的截断是
#: `rows[: max(1, min(int(max_comments), 50))]` —— 无论调用方传多大，
#: 实际送进 LLM 的评论**永不超过 50 条**。
#:
#: 这个常量用于**自校验快照里的位置索引**：越界索引不得抬高下界。
_MAX_ANALYZED_COMMENTS = 50


def estimate_analyzed_comment_count(
    snap: CommentAnalysisSnapshot,
    *,
    available_comments: Optional[int] = None,
) -> int:
    """从快照**下界**估计实际参与分析的评论条数。

    `CommentAnalysisSnapshot` 不持久化 `comments_used`，因此**无法精确恢复**。
    可推的下界来自两处位置索引：

    - `golden_quote_sources`：由 `comment_evidence.locate_quote` 写入，
      取值来自 `enumerate(comments)` → **0 起**下标
    - `consensus_claims[*].source_indices`：由 `comment_analyzer` 显式做过
      「1 起 → 0 起」转换（`n - 1 if n >= 1 else n`）→ 也是 **0 起**

    两处统一为 0 起，因此下界 = 最大下标 + 1
    （即「至少有这么多条评论参与过分析」）。

    ### 索引有效性自校验（审查 J-1）

    上游确实会拒绝越界索引（`comment_consensus.validate_claims` 的
    `0 <= n < total`；`comment_evidence.locate_quote` 返回 `enumerate` 下标），
    **但快照自身不携带该约束** —— 快照里没有存 `len(texts)`。

    因此本函数**必须自校验**：给定 `available_comments`（本次可用的评论条数）
    与硬上限 `_MAX_ANALYZED_COMMENTS`，**越界索引一律忽略**，
    绝不允许一个非法索引把下界抬高（否则 `comments_used` 会虚高、
    进而误导「实际参与分析的数量」）。

    - `available_comments` 为 None 时，仍用硬上限 50 兜底校验
    - 所有索引都非法 → 返回 0（**不得**回退成可用评论总量）

    返回 0 表示**无从推断** —— 调用方**不得**用「可用评论总量」替代。
    """
    # 有效上界：可用评论数与硬上限取小
    if available_comments is None:
        upper = _MAX_ANALYZED_COMMENTS
    else:
        upper = max(0, min(int(available_comments), _MAX_ANALYZED_COMMENTS))

    idx_max = -1

    for i in snap.golden_quote_sources or []:
        try:
            n = int(i)
        except (TypeError, ValueError):
            continue
        # 越界索引不参与下界计算
        if 0 <= n < upper:
            idx_max = max(idx_max, n)

    for claim in snap.consensus_claims or []:
        if not isinstance(claim, dict):
            continue
        for i in claim.get("source_indices") or []:
            try:
                n = int(i)
            except (TypeError, ValueError):
                continue
            if 0 <= n < upper:
                idx_max = max(idx_max, n)

    return idx_max + 1 if idx_max >= 0 else 0


def _snapshot_sample_comments(
    bundle: NoteBundle, snap: CommentAnalysisSnapshot
) -> List[EvidenceRef]:
    """把快照的 `golden_quotes` 按位置索引回查成 `EvidenceRef`。

    `golden_quote_sources` 是**位置索引**（`CommentAnalysisSnapshot` 注释明写
    「采集层未保留真实评论 ID，这里是位置索引，不是真实 ID」），
    因此回查出的 `comment_id` 一律为 `None`。
    """
    refs: List[EvidenceRef] = []
    quotes = snap.golden_quotes or []
    sources = snap.golden_quote_sources or []
    for i, quote in enumerate(quotes):
        text = (quote or "").strip()
        if not text:
            continue
        src_idx = None
        if i < len(sources):
            try:
                src_idx = int(sources[i])
            except (TypeError, ValueError):
                src_idx = None
        refs.append(
            EvidenceRef(
                note_id=bundle.note_id,
                kind="comment",
                comment_id=None,
                excerpt=text[:_MAX_EXCERPT],
                source="research_bundle",
                verified=True,
                evidence_id=None,
            )
        )
    return refs


# ── 材料块构造 ──────────────────────────────────────────────────────────────


def _extract_shown_comment_texts(work: OwnWorkRecord) -> List[str]:
    """该篇**实际提供给综合器**的评论原文（唯一实现）。

    ## 为什么是共享助手（审查修正 3）

    `comments_shown` 统计必须与**实际提供给综合器的条数**一致。
    「两份实现恰好一致」不是保证 —— 常量被改动、过滤规则被调整时，
    两处会静默漂移。因此材料块与统计**共用同一个函数**，
    保证**结构性一致**。

    ## 规则（与 S2 既有材料块行为完全一致，**不改变任何行为**）

    1. 遍历 `work.comments`（原序）
    2. `text = (c.text or "").strip()` —— **跳过空白**
    3. 追加 `text[:120]`（内容截断到 120 字符，**不改变条数**）
    4. 累计到 `_MAX_COMMENTS_SHOWN`（12）条即停止

    ⚠️ **不做去重** —— 与材料块一致（去重会让多义摘录绕过闸门）。
    """
    out: List[str] = []
    for c in work.comments or []:
        text = (c.text or "").strip()
        if not text:
            continue
        out.append(text[:120])
        if len(out) >= _MAX_COMMENTS_SHOWN:
            break
    return out


def build_materials_block(
    works: Sequence[OwnWorkRecord],
    singles: Sequence[SingleNoteCommentAnalysis],
) -> str:
    """构造送进 Prompt 的材料块。

    与 Module B 的 `_materials_block` 结构对齐，但：
    - 评论**不输出 comment_id**（采集层无真实 ID，且不得编造）
    - **区分两个评论计数**（审查 J-2）：
      - `comments_analyzed_lower_bound`：**历史评论分析快照**的分析范围下界
        （该快照由另一轮 LLM 分析生成，本轮**并未**重跑）
      - `comments_shown`：**本轮实际提供给综合器的**评论原文条数

    ⚠️ **措辞纪律**：绝不能让模型把 `comments_shown` 当成
    `comments_analyzed_lower_bound` 的代表样本 —— 否则模型会高估证据密度，
    把 12 条示例当成 50 条分析的结论。

    ⚠️ 材料块只含**评论文本**，不含 `attribution_ok` 等任何内部标志。
    """
    by_id = {s.note_id: s for s in singles}
    parts: List[str] = []
    for w in works:
        s = by_id.get(w.note_id)
        # ⚠️ 复用共享助手 → 与 `comments_shown` 统计**结构性一致**
        comments = _extract_shown_comment_texts(w)

        analyzed = (s.comments_used if s else 0) or 0
        available = len(w.comments or [])
        lines = [
            f"### note_id={w.note_id}",
            f"title={w.title or ''}",
            f"body={(w.content or '')[:MATERIAL_BODY_MAX_CHARS]}",
        ]
        if s is not None and s.status == "success":
            lines.append(f"discussion_topic={s.discussion_topic}")
            lines.append(f"consensus={s.agreement}")
            lines.append(f"controversy={s.disagreement}")
            lines.append(f"core_viewpoints={s.core_viewpoints_text}")
            # ── 两个计数必须分开呈现（审查 J-2）──
            lines.append(
                f"comments_analyzed_lower_bound={analyzed} "
                f"comments_available={available} "
                f"comments_shown={len(comments)}"
            )
            lines.append(
                "comments_count_note="
                f"comments_analyzed_lower_bound 是**历史评论分析快照**的分析范围下界"
                f"（该快照由另一轮分析生成，本轮未重跑）；"
                f"comments_shown 是本次实际提供给你的评论原文条数"
                f"（上限 {_MAX_COMMENTS_SHOWN} 条）。"
                "**不得**将 comments_shown 视为 comments_analyzed_lower_bound 的代表样本，"
                "**不得**据此推断这些评论的代表性或占比。"
            )
        lines.append("comments:")
        lines.extend(f"- {c}" for c in comments)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


# ── 后处理：证据校验与发现校验 ──────────────────────────────────────────────


@dataclass
class ValidatedFinding:
    """通过证据校验的发现（后处理与映射层之间的中间结构）。

    刻意**不复用** `ResearchSynthesisFinding`（那是模型输出契约）：
    - 模型契约里 `supporting_evidence` 是**未校验**的原始输入
    - 本结构里的 `supporting` / `counter` 是**已核验**的证据
    - 混用会让「模型声称」与「后端认定」边界消失
    """

    title: str
    observation: str
    why: str
    kind: str
    note_ids: List[str]
    supporting: List[EvidenceRef]
    counter: List[EvidenceRef]
    claims: List[Any]
    limitations: str
    unverifiable: bool
    # ⚠️ 属性名**必须**与 `module_b_claims_coverage` 读取的一致
    #    （`claims_coverage_passed` / `claims_coverage_notes`），
    #    否则 `classify_claims_coverage` 读不到 → 判定失真。
    claims_coverage_passed: bool
    claims_coverage_notes: List[str]
    # 证据层拒收原因（与 claims 结构覆盖**分离**，
    # 不参与 `classify_claims_coverage` 判定）
    evidence_reject_notes: List[str] = field(default_factory=list)


def process_synthesis_output(
    out: ResearchSynthesisOut,
    *,
    works: Sequence[OwnWorkRecord],
    allowed_note_ids: Set[str],
    max_findings: int = 6,
    max_evidence_per_finding: int = 5,
) -> Tuple[List["ValidatedFinding"], List[str]]:
    """校验并裁剪模型输出，返回 (有效发现, 拒收原因)。

    判定顺序（**照搬 Module B**，仅阈值不同）：

    1. `note_ids` 全部无效 → 拒收
    2. **有效 note_ids < 1** → 拒收
       （Module B 是 < 2；选题研究允许单篇）
    3. 支持/反例证据逐条核验（`verify_evidence_list`）
    4. 证据 note_id 必须落在本发现声明的 `note_ids` 内
    5. `observation` 为空 → 拒收
    6. `kind` 不在 `fact`/`observation`/`hypothesis` → 归一为 `observation`
    7. 无任何可核验支持证据 → `unverifiable`；且 `kind == "fact"` → **丢弃**
    8. claims 结构覆盖校验（`verify_claim_coverage`）—— **不丢弃发现**，
       只把可追踪原因写入 `claims_coverage_notes`
    9. 证据条数上限裁剪（`max_evidence_per_finding`）
    """
    rejects: List[str] = []
    results: List[ResearchSynthesisFinding] = []

    for row in out.findings or []:
        row_rejects: List[str] = []

        raw_note_ids = [str(x or "").strip() for x in (row.note_ids or [])]
        valid_ids = [nid for nid in raw_note_ids if nid and nid in allowed_note_ids]
        invalid_ids = [nid for nid in raw_note_ids if nid not in valid_ids]
        if invalid_ids:
            row_rejects.append("invalid_note_ids:" + ",".join(invalid_ids))

        # 阈值：允许单篇（Module B 为 < 2）
        if len(valid_ids) < 1:
            rejects.append("no_valid_note_ids")
            rejects.extend(row_rejects)
            continue

        supports, sup_rejects = verify_evidence_list(
            [_evidence_to_dict(e) for e in (row.supporting_evidence or [])],
            works=works,
            allowed_note_ids=allowed_note_ids,
        )
        counters, ctr_rejects = verify_evidence_list(
            [_evidence_to_dict(e) for e in (row.counter_evidence or [])],
            works=works,
            allowed_note_ids=allowed_note_ids,
        )
        row_rejects.extend(sup_rejects)
        row_rejects.extend(ctr_rejects)

        # 证据 note 必须落在本发现声明的 note_ids 内
        supports = [e for e in supports if e.note_id in valid_ids]
        counters = [e for e in counters if e.note_id in valid_ids]

        text = str(row.observation or "").strip()
        if not text:
            rejects.append("empty_observation")
            rejects.extend(row_rejects)
            continue

        kind = str(row.kind or "observation")
        if kind not in ("fact", "observation", "hypothesis"):
            kind = "observation"

        # 无可核验支持证据 → 不可验证；fact 必须可核验
        unverifiable = len(supports) == 0
        if unverifiable and kind == "fact":
            rejects.append("fact_without_verifiable_evidence")
            rejects.extend(row_rejects)
            continue

        # claims 结构覆盖校验 —— 失败不丢弃发现
        claims = list(row.claims or [])
        coverage_passed, coverage_notes = verify_claim_coverage(
            claims,
            supporting_evidence=supports,
            counter_evidence=counters,
        )
        # ⚠️ **只把 coverage_notes 放进 claims_coverage_notes**。
        # 证据拒收原因（sup_rejects / ctr_rejects）是**证据层**问题，
        # 混进 claims_coverage_notes 会让 `classify_claims_coverage`
        # 因「notes 非空」直接判 failed —— 把证据拒收误报成结构覆盖失败。
        # 证据拒收原因另存 `_evidence_reject_notes`，不参与 coverage 判定。

        # 证据条数上限（先支持后反例，保证支持证据不被反例挤掉）
        if len(supports) > max_evidence_per_finding:
            supports = supports[:max_evidence_per_finding]
        remaining = max(0, max_evidence_per_finding - len(supports))
        if len(counters) > remaining:
            counters = counters[:remaining]

        results.append(
            ValidatedFinding(
                title=row.title or "",
                observation=text,
                why=row.why or "",
                kind=kind,  # type: ignore[arg-type]
                note_ids=valid_ids,
                supporting=supports,
                counter=counters,
                claims=claims,
                limitations=row.limitations or "",
                unverifiable=unverifiable,
                claims_coverage_passed=coverage_passed,
                claims_coverage_notes=list(coverage_notes or []),
                evidence_reject_notes=list(row_rejects)[:20],
            )
        )

    # 上限裁剪
    if len(results) > max_findings:
        results = results[:max_findings]

    return results, rejects


def _evidence_to_dict(e: Any) -> Dict[str, Any]:
    """证据对象 → dict（喂给 `verify_raw_evidence` 的 dict 分支）。"""
    if isinstance(e, dict):
        return e
    return {
        "evidence_id": getattr(e, "evidence_id", None),
        "note_id": getattr(e, "note_id", ""),
        "kind": getattr(e, "kind", ""),
        "excerpt": getattr(e, "excerpt", ""),
        "comment_id": getattr(e, "comment_id", None),
    }


def locate_excerpt_in_materials(
    excerpt: str,
    works: Sequence[OwnWorkRecord],
) -> Optional[Tuple[str, str, Optional[str], str]]:
    """在选题研究材料中做**跨篇唯一定位**（显式入口）。

    直接复用 `module_b_evidence.locate_excerpt_across_works` ——
    该函数同样被 `verify_raw_evidence` 的「无 note_id」分支调用，
    此处显式暴露是为了让「模型漏填 note_id」的定位路径
    在选题研究侧可单独观测与测试。

    返回 `(note_id, kind, comment_id, canon_excerpt)`；
    **零命中或多义均返回 None**（禁止默认第一篇）。

    ⚠️ 多义即拒收 —— 这要求原始 `comments_raw` 在此之前**不得去重**。
    """
    return locate_excerpt_across_works(excerpt, works)


# ── 映射层：ResearchSynthesisFinding → ResearchFinding ──────────────────────


def _to_research_evidence_ref(e: EvidenceRef) -> ResearchEvidenceRef:
    """`EvidenceRef` → `ResearchEvidenceRef`（交付契约）。

    抽取为助手供支持侧 / 反例侧复用（**行为不变**）。
    """
    return ResearchEvidenceRef(
        note_id=e.note_id,
        kind=e.kind,  # type: ignore[arg-type]
        excerpt=(e.excerpt or "")[:_MAX_EXCERPT],
        comment_id=e.comment_id,
        # ⚠️ source 如实反映取材路径；不沿用 Module B 的 opencli_comments
        source="research_bundle",
        # ✅ verified=True 仅代表「摘录通过唯一匹配」，
        #    **不代表**采集期归属已验证。
        verified=True,
        evidence_id=e.evidence_id,
    )


def map_to_research_findings(
    findings: Sequence["ValidatedFinding"],
    *,
    max_evidence_per_finding: int = 5,
) -> List[ResearchFinding]:
    """把已校验的发现映射成交付契约 `ResearchFinding`。

    **所有计数由后端从 evidence 重算，绝不采信模型声称**。

    ### 正反证据分离（S3-B · D1）

    支持证据与反例**分别成列**（`supporting_evidence` / `counter_evidence`），
    `evidence` 是两者的**合并展示列表**。

    🔒 **裁剪顺序**：先分离 → 各自去重 → 各自裁剪 → 再合并。
    这样合并列表与两个分离列表**结构性一致**，
    不会因「合并后整体裁剪」而导致两侧条数与展示不符。

    ⚠️ **跨侧重复**：同一摘录可能同时出现在支持侧与反例侧
    （`verify_evidence_list` 对两侧**各自独立**去重，
    `verify_claim_coverage` 只记 `EVIDENCE_SIDE_MISMATCH` 而**不丢弃**）。
    此时**两侧都保留** —— **绝不静默删除反例**（隐藏反例比暴露矛盾更危险）。
    因此 `evidence_count` 按**去重后**条数计，**不等于** `len(evidence)`。

    ### 计数口径

    | 字段 | 定义 |
    |---|---|
    | `note_count` | **全部**已核验证据（支持 + 反证）覆盖的去重笔记数 |
    | `evidence_count` | 全部已核验证据**去重后**的条数 |
    | `comment_evidence_count` | 其中 `kind=comment` 的条数 |
    | `supporting_evidence_count` | **交付展示的**支持证据条数（去重+裁剪后） |
    | `supporting_note_count` | **支持证据**覆盖的去重笔记数 |

    ⚠️ `supporting_evidence_count` 是**交付展示条数**，
    可能**小于**档位判定所用的「完整通过校验的支持证据数量」。
    二者不可混用（审查修正 2）。

    但**置信措辞与下一步建议**以「**支持证据**覆盖的笔记数」为准
    —— 反证再多也不能抬高置信度（审查修正 3）。

    ⚠️ 档位判定入参**保持 S2 已有行为** —— 继续用 `ValidatedFinding.supporting`
    （完整通过校验的支持证据；`process_synthesis_output` 已按
    `max_evidence_per_finding` 裁剪过一次），**不改成**映射层二次裁剪后的结果，
    **不修改** `_evidence_tier` 的规则与阈值。
    """
    out: List[ResearchFinding] = []
    for i, f in enumerate(findings):
        supports = list(f.supporting or [])
        counters = list(f.counter or [])

        # ① 各自转换为交付契约
        sup_refs = [_to_research_evidence_ref(e) for e in supports]
        ctr_refs = [_to_research_evidence_ref(e) for e in counters]

        # ② 各自去重（证据通过校验后才按契约去重 —— 顺序纪律不变）
        sup_refs = _dedupe_evidence(sup_refs)
        ctr_refs = _dedupe_evidence(ctr_refs)

        # ③ 裁剪：先支持后反例（S2 既有优先级不变）
        sup_refs = sup_refs[:max_evidence_per_finding]
        remaining = max(0, max_evidence_per_finding - len(sup_refs))
        ctr_refs = ctr_refs[:remaining]

        # ④ 🔒 合并列表 = 分离列表拼接（结构性一致；跨侧重复**两侧都保留**）
        evidence_refs = sup_refs + ctr_refs

        # 计数：后端重算（全部证据，去重后）
        dedup_all = _dedupe_evidence(evidence_refs)
        note_count = len({r.note_id for r in dedup_all})
        evidence_count = len(dedup_all)
        comment_evidence_count = sum(1 for r in dedup_all if r.kind == "comment")

        # 支持证据覆盖范围（置信判定专用，与上面分离）
        supporting_note_ids = {e.note_id for e in supports}
        supporting_evidence_count = len(supports)

        # ── 交付展示的支持证据口径（映射层去重+裁剪后）────────
        display_supporting_count = len(sup_refs)
        display_supporting_note_count = len({r.note_id for r in sup_refs})

        title = _clean_title(f.title) or _fallback_title(f.observation)
        limitations = _compose_limitations(
            f,
            note_count=note_count,
            supporting_note_count=len(supporting_note_ids),
            has_counter=bool(counters),
        )

        out.append(
            ResearchFinding(
                finding_id="rf_%02d" % (i + 1),
                title=title,
                finding=f.observation,
                why=(f.why or "").strip(),
                evidence=evidence_refs,
                # ── 正反证据分离（S3-B · D1）────────────────────
                supporting_evidence=sup_refs,
                counter_evidence=ctr_refs,
                supporting_evidence_count=display_supporting_count,
                supporting_note_count=display_supporting_note_count,
                # ⚠️ 旧记录无 kind 时传 None，**不得**擅自归类为 observation
                kind=(
                    f.kind
                    if getattr(f, "kind", None)
                    in ("fact", "observation", "hypothesis")
                    else None
                ),
                note_count=note_count,
                evidence_count=evidence_count,
                comment_evidence_count=comment_evidence_count,
                confidence_phrase=_confidence_phrase(
                    note_count=note_count,
                    evidence_count=evidence_count,
                    supporting_note_count=len(supporting_note_ids),
                    supporting_evidence_count=supporting_evidence_count,
                    has_counter=bool(counters),
                ),
                limitations=limitations,
                next_actions=_next_actions(
                    note_count=note_count,
                    supporting_note_count=len(supporting_note_ids),
                    supporting_evidence_count=supporting_evidence_count,
                    has_counter=bool(counters),
                ),
                evidence_strength=_evidence_strength(
                    note_count=note_count,
                    evidence_count=evidence_count,
                    supporting_note_count=len(supporting_note_ids),
                    supporting_evidence_count=supporting_evidence_count,
                    has_counter=bool(counters),
                ),
                scope_hint=_scope_hint(
                    note_count=note_count,
                    declared_note_count=len(f.note_ids or []),
                ),
            )
        )
    return out


def _dedupe_evidence(refs: Sequence[ResearchEvidenceRef]) -> List[ResearchEvidenceRef]:
    """证据去重（按 note_id + kind + 归一化 excerpt）。

    **只在证据通过校验后执行** —— 绝不在唯一摘录匹配之前去重。
    """
    seen: Set[str] = set()
    out: List[ResearchEvidenceRef] = []
    for r in refs:
        key = "%s|%s|%s" % (
            r.note_id,
            r.kind,
            normalize_text(r.excerpt)[:60],
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _clean_title(raw: str) -> str:
    """清理 + 长度校验 `title`。返回空串表示不可用（需兜底）。"""
    text = (raw or "").strip()
    # 去掉包裹引号与首尾空白
    text = text.strip("「」\"'“”‘’ ")
    text = " ".join(text.split())
    if not text:
        return ""
    if len(text) > _MAX_TITLE_LEN:
        text = text[:_MAX_TITLE_LEN].rstrip()
    return text


def _fallback_title(observation: str) -> str:
    """`title` 兜底：取 observation 首句，截断到目标长度。

    后端兜底，**不是**从 claims 拼接（审查要求 Q3）。
    """
    text = (observation or "").strip()
    if not text:
        return "未命名发现"
    # 取首个句读
    for sep in ("。", "；", "！", "？", "\n"):
        idx = text.find(sep)
        if 0 < idx <= _TITLE_TARGET[1]:
            text = text[:idx]
            break
    text = text.strip("「」\"'“”‘’ ，,。；;、 ")
    if len(text) > _MAX_TITLE_LEN:
        text = text[:_MAX_TITLE_LEN].rstrip()
    return text or "未命名发现"


def _compose_limitations(
    f: "ValidatedFinding",
    *,
    note_count: int,
    supporting_note_count: int,
    has_counter: bool,
) -> str:
    """组装发现的局限说明。

    必须包含：
    - 模型给的自身局限（若非空）
    - 覆盖范围事实（涉及笔记数 / 支持证据覆盖数）
    - 采集层归属不可验证的边界
    - 存在反例时明写
    """
    parts: List[str] = []
    model_limit = (f.limitations or "").strip()
    if model_limit:
        parts.append(model_limit)

    declared = len(f.note_ids or [])
    parts.append(
        "本次发现涉及 %d 篇笔记，其中 %d 篇有已核验支持证据；"
        "材料按互动量排序选取，可能偏向热门笔记，不代表领域全貌。"
        % (declared or note_count, supporting_note_count)
    )
    if has_counter:
        parts.append("本方向存在已核验的反例，结论应按有限观察理解。")
    parts.append(
        "证据可回溯到具体笔记的具体评论文本，但采集层未保留评论归属校验标记，"
        "无法验证评论与笔记的归属关系。"
    )

    # 程序性兜底：单篇材料时的共性措辞越界
    # ⚠️ 检查范围覆盖 title / observation / why（审查 J-3 G-3）——
    #    标题最可能被单独展示，标题越界 = 用户直接看到越界结论。
    overreach_hits = detect_cross_post_overreach_in_fields(
        {
            "title": f.title,
            "observation": f.observation,
            "why": f.why,
        },
        declared_note_count=declared,
    )
    warning = format_overreach_warning(overreach_hits, declared_note_count=declared)
    if warning:
        parts.append(warning)
    return " ".join(parts)


def detect_evidence_coverage_mismatch(
    *,
    declared_note_ids: Sequence[str],
    evidence_note_ids: Sequence[str],
    fields: Dict[str, str],
) -> str:
    """检出「结论文字引用了没有证据支撑的笔记」。

    ## 问题（模块 C · P2 · 2.8 实测发现）

    模型可能在 `why` 里写「笔记 A 的评论提到 X，**笔记 B 的评论**也提到 Y」，
    但**只给笔记 A 提供了证据** ⇒ 后端重算出的 `note_count = 1`，
    而文字却引用了 2 篇 ⇒ **计数与文字不一致**，用户会看到
    「结论基于 1 篇笔记，但依据里提到了 2 篇」的自相矛盾。

    ⚠️ 这**不是**「单篇推广为共性」的越界问题（那个由
    `detect_cross_post_overreach_in_fields` 管）——
    这是**声明与证据的覆盖范围不一致**。

    ## 判据（⚠️ 低成本程序性兜底，不是语义保证）

    1. `declared_note_ids`（模型声明的 note_ids）**多于** `evidence_note_ids`
       （实际有核验证据的 note_ids）⇒ **有笔记被声明但无证据**。
    2. 且该笔记的 id 在 `fields` 的文字里**被提到** ⇒ 文字确实引用了它。

    ⚠️ **只做 id 级判断** —— 笔记 id 是稳定标识，比关键词猜测可靠。
    ⚠️ **不改写**模型原文（改写会掩盖问题）。
    ⚠️ **不丢弃**发现 —— 材料可能确实充分，只是证据没给全
    ⇒ 只把冲突写进 `limitations`（**显式披露**）。

    ## 返回

    可读的冲突说明；无冲突时返回空串。
    """
    declared = {str(x or "").strip() for x in (declared_note_ids or []) if str(x or "").strip()}
    covered = {str(x or "").strip() for x in (evidence_note_ids or []) if str(x or "").strip()}
    uncovered = declared - covered
    if not uncovered:
        return ""

    mentioned = []
    for field_name, value in (fields or {}).items():
        body = (value or "").strip()
        if not body:
            continue
        hits = [nid for nid in uncovered if nid in body]
        if hits:
            mentioned.append((field_name, hits))

    if not mentioned:
        # ⚠️ 声明了但没证据的笔记**没在文字里被提到** ⇒ 不算文字冲突
        #    （仍可能是证据不全，但不构成「计数与文字不一致」）。
        return ""

    parts = []
    for field_name, hits in mentioned:
        label = _OVERREACH_FIELD_LABELS.get(field_name, field_name)
        parts.append("%s（%s）" % (label, "、".join(sorted(hits))))
    return (
        "⚠️ 该发现的%s引用了没有已核验证据支撑的笔记（声明 %d 篇，"
        "有证据支撑 %d 篇）；这些笔记的原文请以下方证据为准。"
        % ("、".join(parts), len(declared), len(covered))
    )


#: 证据档位（内部统一判定，`confidence_phrase` / `evidence_strength` /
#: `next_actions` 三者**必须**基于同一个档位，措辞不得互相矛盾）。
#:
#: 审查 J-4 / J-6 的修正要点：
#:
#: - 「讨论存在分歧」与「当前发现得到支持」是**两件事** ——
#:   只有反例、没有支持证据时，**不得**因为存在分歧就抬高强度。
#: - 行动建议必须体现证据档位 —— 未达「证据相对充分」时，
#:   **不得**给出无条件的「可基于此方向进入创作」。
_EVIDENCE_TIER_STRONG = "strong"      # 证据相对充分
_EVIDENCE_TIER_MEDIUM = "medium"      # 证据有限（含存在反例、但有实质支持）
_EVIDENCE_TIER_WEAK = "weak"          # 目前证据不足


def _evidence_tier(
    *,
    supporting_note_count: int,
    supporting_evidence_count: int,
    has_counter: bool,
) -> str:
    """**唯一**的证据档位判定点（审查 J-4 / J-6）。

    | 条件 | 档位 |
    |---|---|
    | 有支持证据 **且** 有反例 | `medium` —— 存在实质讨论，但结论有边界 |
    | **无**支持证据（只有反例，或全无） | `weak` —— 不得因分歧而抬高强度 |
    | 支持覆盖 ≥4 篇 **且** 支持证据 ≥8 条 | `strong` |
    | 支持覆盖 ≥2 篇 | `medium` |
    | 其余（支持覆盖 <2 篇） | `weak` |

    ⚠️ **反例不参与强度判定，只影响措辞**。
    `has_counter=True` 不会把 `weak` 抬成 `medium` ——
    「有分歧」不等于「当前发现得到支持」（审查 J-6）。
    """
    if supporting_evidence_count <= 0:
        # 无任何有效支持证据 → 无论有没有反例，都不构成支持
        return _EVIDENCE_TIER_WEAK
    if has_counter:
        # 有实质支持 + 有分歧 → medium（有讨论但结论有边界）
        return _EVIDENCE_TIER_MEDIUM
    if supporting_note_count >= 4 and supporting_evidence_count >= 8:
        return _EVIDENCE_TIER_STRONG
    if supporting_note_count >= 2:
        return _EVIDENCE_TIER_MEDIUM
    return _EVIDENCE_TIER_WEAK


def _confidence_phrase(
    *,
    note_count: int,
    evidence_count: int,
    supporting_note_count: int,
    supporting_evidence_count: int,
    has_counter: bool,
) -> str:
    """置信措辞（后端按规则生成，不由 LLM 自由发挥）。

    ⚠️ **不得仅凭总 note_count / evidence_count 推断**（审查修正 3）：
    判定只看「**支持证据**覆盖的笔记数」+「**支持证据条数**」。

    措辞与 `_evidence_tier` 的档位**严格对应**：

    | 档位 | 措辞 |
    |---|---|
    | `weak` | 「目前证据不足」 |
    | `medium` | 「证据有限」/「证据有限（存在反例）」 |
    | `strong` | 「证据相对充分」 |

    `note_count` / `evidence_count` 保留在签名里是为了让调用方看到
    **总量与支持量是两回事**，但**不参与**档位判定（审查 J-5：不阻塞）。
    """
    tier = _evidence_tier(
        supporting_note_count=supporting_note_count,
        supporting_evidence_count=supporting_evidence_count,
        has_counter=has_counter,
    )
    if tier == _EVIDENCE_TIER_STRONG:
        return "证据相对充分"
    if tier == _EVIDENCE_TIER_WEAK:
        return "目前证据不足"
    if has_counter:
        return "证据有限（存在反例）"
    return "证据有限"


def _evidence_strength(
    *,
    note_count: int,
    evidence_count: int,
    supporting_note_count: int,
    supporting_evidence_count: int,
    has_counter: bool,
) -> str:
    """证据强度档位（供 Writer 交接使用）。

    直接采用 `_evidence_tier` 的**同一档位**（审查 J-4 / J-6）——
    不再由措辞反推，避免「措辞说有限、强度说 strong」这类错配。

    ⚠️ 「有反例」**不会**把 `weak` 抬成 `medium`：
    「讨论存在分歧」≠「当前发现得到支持」。
    只有当存在**有效支持证据**时，反例才对应 `medium`
    （表达「有实质讨论、但结论有边界」）。
    """
    tier = _evidence_tier(
        supporting_note_count=supporting_note_count,
        supporting_evidence_count=supporting_evidence_count,
        has_counter=has_counter,
    )
    if tier == _EVIDENCE_TIER_STRONG:
        return "strong"
    if tier == _EVIDENCE_TIER_MEDIUM:
        return "medium"
    return "weak"


def _next_actions(
    *,
    note_count: int,
    supporting_note_count: int,
    supporting_evidence_count: int,
    has_counter: bool,
) -> List[str]:
    """下一步建议（后端按条件生成）。

    ⚠️ **不得仅凭总 note_count / evidence_count 推断**（审查修正 3）：
    以「**支持证据**覆盖的笔记数」为准 —— 单篇材料即使摘录很多，
    也不构成跨材料覆盖。

    ⚠️ **建议必须体现证据档位**（审查 J-4）：
    未达「证据相对充分」时，**不得**给出无条件的「可基于此方向进入创作」。

    | 档位 / 条件 | 建议 |
    |---|---|
    | 有反例 | 先确认分歧点，再决定是否采用（**优先于**创作建议） |
    | `weak`（支持覆盖 <2 篇 / 无支持证据） | 建议补充材料，暂不作方向性判断 |
    | `medium`（证据有限） | 可继续探索，或作为**暂定方向**创作（须标注覆盖有限） |
    | `strong`（证据相对充分） | 可基于该方向进入创作 |
    """
    if has_counter:
        return [
            "该方向存在反例，建议先确认反例所指的具体分歧点，再决定是否采用。"
        ]

    tier = _evidence_tier(
        supporting_note_count=supporting_note_count,
        supporting_evidence_count=supporting_evidence_count,
        has_counter=has_counter,
    )

    if tier == _EVIDENCE_TIER_WEAK:
        return ["该方向材料不足，可选择补充采集后再看"]
    if tier == _EVIDENCE_TIER_STRONG:
        return ["可基于此方向进入创作"]
    # medium：证据有限 —— 允许继续探索/暂定创作，但**必须**标注覆盖有限
    return [
        "可继续探索该方向；材料覆盖有限，如据此创作请作为暂定方向并注意结论边界。"
    ]


def _scope_hint(*, note_count: int, declared_note_count: int) -> str:
    """材料范围提示 —— 单篇材料不得表述为跨帖共性。"""
    if declared_note_count <= 1:
        return "单篇材料：结论仅限该篇笔记及其评论范围内，不构成跨帖共性或领域趋势。"
    return "多篇材料：结论基于 %d 篇笔记的公开讨论，不代表领域全貌。" % declared_note_count


#: 单篇材料时不得出现的**共性/趋势措辞**（审查要求 Q4 的程序性兜底）。
#:
#: 这些词出现在单篇发现的正文里，说明模型把单篇材料推广成了共性结论。
#: 后端**不改写**模型文本（避免掩盖问题），但必须在 `limitations` 中暴露冲突。
_CROSS_POST_OVERREACH_MARKERS = (
    "多篇",
    "跨帖",
    "跨篇",
    "普遍",
    "广泛",
    "一致认为",
    "共同显示",
    "共同认为",
    "大家都",
    "所有人",
    "整个领域",
    "行业趋势",
    "领域趋势",
    "趋势显示",
    "大量读者",
    "大多数读者",
)


def detect_cross_post_overreach(
    text: str, *, declared_note_count: int
) -> List[str]:
    """检出「单篇材料被推广为跨帖共性 / 领域趋势」的措辞（单字段）。

    见 `detect_cross_post_overreach_in_fields` 的完整说明。
    本函数是单字段便捷入口。
    """
    hits = detect_cross_post_overreach_in_fields(
        {"text": text}, declared_note_count=declared_note_count
    )
    out: List[str] = []
    for field_hits in hits.values():
        for h in field_hits:
            if h not in out:
                out.append(h)
    return out


def detect_cross_post_overreach_in_fields(
    fields: Dict[str, str], *, declared_note_count: int
) -> Dict[str, List[str]]:
    """对**多个字段**检出「单篇材料被推广为跨帖共性 / 领域趋势」的措辞。

    ## 为什么需要程序性兜底

    Prompt 里已明写「单篇材料不得表述为跨帖共性」，但 **Prompt 约束不是保证** ——
    模型仍可能写出「多篇笔记共同显示…」这类越界表述。

    选题研究的证据机制是「摘录逐字可核验」，但**结论表述**不受摘录校验保护。
    因此必须有一层程序性检查，把越界暴露到 `limitations`，
    让下游（前端 / Writer）能看到「这条结论的措辞超出了材料支持范围」。

    ## 检查范围（审查 J-3 G-3）

    必须覆盖 **`title` / `observation` / `why`** 三处 ——
    标题是最可能被**单独展示**给用户的字段：正文即使加了局限提示，
    标题若越界，用户仍会直接看到越界结论。

    顶层 `summary` 属于**全局**范围，不在本函数处理
    （由 `build_research_topics_result` 单独汇总到全局 `limitations`）。

    ## 边界

    - ❌ **不改写**模型原文（改写会掩盖问题，且属于语义判断）
    - ❌ 不丢弃发现（材料可能是充分的，只是措辞越界）
    - ✅ 只在 `declared_note_count <= 1`（单篇）时启用
    - ✅ 命中词写入 `limitations`，作为**显式边界声明**
    - ⚠️ **关键词法不是语义保证**（审查 J-3 G-1，判定为延后）：
      同义变体（「不少人提到」等）可能漏检。本阶段**不扩充词表**、
      **不做语义检测** —— Prompt 是主约束，本函数是低成本兜底。
    """
    if declared_note_count > 1:
        return {}

    out: Dict[str, List[str]] = {}
    for field_name, value in (fields or {}).items():
        body = (value or "").strip()
        if not body:
            continue
        hits: List[str] = []
        for marker in _CROSS_POST_OVERREACH_MARKERS:
            if marker in body and marker not in hits:
                hits.append(marker)
        if hits:
            out[field_name] = hits
    return out


#: 字段名 → 中文标签（用于拼装可读的局限说明）。
_OVERREACH_FIELD_LABELS = {
    "title": "标题",
    "observation": "发现正文",
    "why": "判断依据",
    "summary": "总体概括",
}


def format_overreach_warning(
    hits_by_field: Dict[str, List[str]], *, declared_note_count: int
) -> str:
    """把越界命中拼成一句可读的局限说明。

    - ❌ 不改写模型原文
    - ✅ 明写是哪个字段越界、命中了什么词、材料只有几篇
    """
    if not hits_by_field:
        return ""
    parts: List[str] = []
    for field_name, markers in hits_by_field.items():
        label = _OVERREACH_FIELD_LABELS.get(field_name, field_name)
        parts.append("%s（%s）" % (label, "、".join(markers)))
    return (
        "⚠️ 该发现的%s中出现了超出单篇材料支持范围的措辞："
        "本次只有 %d 篇材料，不足以支撑跨帖共性或领域趋势结论，请按单篇范围理解。"
        % ("、".join(parts), declared_note_count)
    )


# ── 轻量综合器：LLM 调用 ───────────────────────────────────────────────────


def build_direction_block(direction: str) -> str:
    """构造送进 Prompt 的「本轮研究方向」块。

    ⚠️ **S8 批次 4.5 · P1「方向进综合」**（2026-12-01）。

    ## 为什么需要

    用户在第一轮敲定的方向，此前只影响「**采集什么**」（定向采集的检索词），
    **不影响**「**结论怎么写**」—— `synthesize_findings` 没有任何方向参数，
    ⇒ 第二轮的 Findings 可能与用户敲定的方向无关
    ⇒ 用户视角：「我明明说了要写暗黑童话氛围向，它给我总结成别的」。

    ## 口径

    - **无方向**（第一轮 / 老会话）⇒ 返回**空串** ⇒ Prompt 不加任何方向约束
      ⇒ **行为与改造前完全一致**（不改变既有结论）。
    - **有方向** ⇒ 返回一段明确的方向说明，Prompt 据此**筛选和收窄**讨论。

    ⚠️ **方向不得用来编造**：Prompt 里同时写明「方向与材料冲突时以材料为准」。
    """
    d = (direction or "").strip()
    if not d:
        return ""
    return (
        "本轮已确认的研究方向如下（**只用于筛选与收窄讨论，不得据此编造材料中"
        "没有的结论**；方向与材料冲突时以材料为准）：\n"
        f"- {d}\n"
        "\n每条发现必须与该方向相关；与方向无关的讨论不作为发现输出。"
    )


def synthesize_findings(
    *,
    works: Sequence[OwnWorkRecord],
    singles: Sequence[SingleNoteCommentAnalysis],
    allowed_note_ids: Set[str],
    created_at: str,
    max_findings: int = 6,
    max_evidence_per_finding: int = 5,
    llm=None,
    direction: str = "",
) -> Tuple[List[ResearchFinding], Dict[str, Any], str]:
    """执行一次主题综合，返回 (发现列表, 观测数据, 总体概括)。

    ### `created_at` 的强制要求

    `classify_claims_coverage` **必须显式传入 `created_at`（当前时间）**。
    否则它会走 `is_pre_contract_record(None) → True` 的保守分支，
    静默退化为 `not_attempted` —— 看起来像「没做检查」，
    实际是「检查通过但被豁免」。这是 S0 阶段发现的硬约束。

    ### `direction`（S8 批次 4.5 · P1）

    本轮**已确认的研究方向**（用户点选的创作方向）。缺省 = 空 ⇒ **行为不变**。
    非空 ⇒ Prompt 追加方向约束，让 Findings 与用户敲定的方向一致。

    ### 第三个返回值 `summary`（2026-12-02 · E3 修复）

    ⚠️ **此前 bug**：LLM 输出了 `summary`（`ResearchSynthesisOut.summary`），
    解析也拿到了，但本函数**只返回 `(findings, obs)`** ⇒ `out.summary` 被丢弃；
    编排层又**硬编码 `summary = ""`** ⇒ 结果里永远是
    「本次研究未生成总体概括」+ `degraded: summary_missing`。
    ⇒ **数据一直都在，只是没传下去。**

    ⚠️ **为什么是独立返回值**（而不是塞进 `obs`）：
    `obs` 是**诊断观测数据**，会落盘成 trace；把业务产物混进去会让 trace
    语义不纯，且 `obs["summary"]` 没有类型约束 ⇒ 容易被当"无用字段"清理掉。

    ⚠️ **空串是合法值**：模型没吐 / 解析失败 ⇒ 返回 `""`
    ⇒ 下游 `build_research_topics_result` 自会写「未生成总体概括」提示
    + `degraded: summary_missing`（**既有逻辑，不需改动**）。

    ### LLM 注入

    `llm` 参数用于测试注入（stub）。未提供时**不调用 LLM** ——
    返回空发现并标注降级。本模块**不做**隐式 LLM 调用，
    调用时机与预算由编排层（S4）掌控。
    """
    obs: Dict[str, Any] = {
        "llm_called": False,
        "parse_error": None,
        "raw_response_chars": 0,
        "model_output_findings": 0,
        "valid_findings": 0,
        "reject_count": 0,
        "claims_coverage_passed_count": 0,
        "claims_coverage_failed_count": 0,
        "duration_ms": None,
    }

    if llm is None:
        obs["parse_error"] = "no_llm_provided"
        return [], obs, ""

    obs["llm_called"] = True
    _t0 = time.perf_counter()
    out = _invoke_synthesis_llm(
        works=works,
        singles=singles,
        llm=llm,
        obs=obs,
        direction=direction,
    )
    obs["duration_ms"] = int((time.perf_counter() - _t0) * 1000)
    if out is None:
        return [], obs, ""

    obs["model_output_findings"] = len(out.findings or [])

    validated, rejects = process_synthesis_output(
        out,
        works=works,
        allowed_note_ids=allowed_note_ids,
        max_findings=max_findings,
        max_evidence_per_finding=max_evidence_per_finding,
    )
    obs["reject_count"] = len(rejects)
    obs["valid_findings"] = len(validated)

    # ✅ claims coverage —— 必须显式传 created_at（当前时间）
    coverage_state = classify_claims_coverage(
        validated,
        created_at=created_at,
        step_attempted=True,
    )
    obs["claims_coverage_state"] = coverage_state
    obs["claims_coverage_passed_count"] = sum(
        1 for f in validated if f.claims_coverage_passed
    )
    obs["claims_coverage_failed_count"] = sum(
        1 for f in validated if not f.claims_coverage_passed
    )
    obs["claims_coverage_summary"] = {
        "observations_total": len(validated),
        "observations_with_claims": sum(1 for f in validated if f.claims),
        "observations_missing_claims": sum(
            1 for f in validated if not f.claims
        ),
        "observations_failed": sum(
            1 for f in validated if not f.claims_coverage_passed
        ),
        "claims_total": sum(len(f.claims or []) for f in validated),
    }

    findings = map_to_research_findings(
        validated, max_evidence_per_finding=max_evidence_per_finding
    )
    # ⚠️ **2026-12-02（E3）**：总体概括**原样透出**（不裁剪、不改写）。
    # ⚠️ 空串是合法值 ⇒ 下游自会写「未生成总体概括」+ `summary_missing`。
    return findings, obs, str(out.summary or "").strip()


def _invoke_synthesis_llm(
    *,
    works: Sequence[OwnWorkRecord],
    singles: Sequence[SingleNoteCommentAnalysis],
    llm: Any,
    obs: Dict[str, Any],
    direction: str = "",
) -> Optional[ResearchSynthesisOut]:
    """调用 LLM 并解析为 `ResearchSynthesisOut`。

    采用与 Module B STAGE12 等价的**手动三步**（prompt → llm → parser），
    以便在 Pydantic 解析前取得原始响应（失败可归因）。

    ⚠️ `direction`（S8 批次 4.5 · P1）：非空 ⇒ Prompt 追加方向约束块。
    """
    from pathlib import Path

    from langchain_core.output_parsers import PydanticOutputParser
    from langchain_core.prompts import ChatPromptTemplate

    parser = PydanticOutputParser(pydantic_object=ResearchSynthesisOut)
    prompt = ChatPromptTemplate.from_template(
        Path("app/prompts/research_topic_synthesis_prompt.txt").read_text(
            encoding="utf-8"
        )
    )
    inputs = {
        "materials_block": build_materials_block(works, singles),
        "format_instructions": parser.get_format_instructions(),
        "research_direction_block": build_direction_block(direction),
    }

    try:
        pv = prompt.invoke(inputs)
        msg = llm.invoke(pv)
        raw = getattr(msg, "content", None)
        if isinstance(raw, list):
            raw = "".join(
                str(b.get("text", "")) if isinstance(b, dict) else str(b)
                for b in raw
            )
        raw = raw or ""
        obs["raw_response_chars"] = len(raw)
        out = parser.invoke(msg)
        return out
    except Exception as e:
        obs["parse_error"] = "%s: %s" % (type(e).__name__, str(e))
        return None


# ── 组装 ────────────────────────────────────────────────────────────────────


def compute_scope_comment_stats(
    works: Sequence[OwnWorkRecord],
    singles: Sequence[SingleNoteCommentAnalysis],
) -> Dict[str, Optional[int]]:
    """计算**整个研究任务**的评论范围统计（按唯一 note_id 去重）。

    ## 口径（审查修正 2）

    | 字段 | 含义 |
    |---|---|
    | `comments_analyzed_lower_bound` | 本次使用的**各笔记**历史评论分析快照中，可确认的分析数量**下界之和** |
    | `comments_shown` | 本轮实际提供给综合器的评论原文条数**之和** |

    ⚠️ 这两个量**都不同于** `comments_available`（可用评论总量）。
    ⚠️ **不得**把任何一个表述为「本轮实际分析了 N 条评论」。

    ## `comments_analyzed_lower_bound` 的三态语义（审查修正 1 / S4 有限 Bug Fix）

    | 情况 | 判据 | 返回 |
    |---|---|---|
    | **没有任何**可确认的分析数量 | 所有篇都无法确认（`status != "success"`、无对应记录，或 `status == "success"` 但 `comments_used == 0`） | `None` —— 「历史数据没有记录」，**不得**转成 0 |
    | **部分已知、部分未知** | 部分篇能确认**正数**下界，其余无法确认 | 已知部分的下界之和，**保留下界语义**（仍是下界，不是精确值） |

    ⚠️ **S4 有限 Bug Fix 的语义修正**：

    `status == "success"` 只说明**有分析快照**，**不代表分析数量可以被确认**。
    `estimate_analyzed_comment_count()` 的契约明写「返回 0 表示**无从推断**」，
    而历史快照存在 `golden_quote_sources` 全空的形态（引文校验通过但位置索引未写入），
    会产出 `status == "success"` + `comments_used == 0`。

    因此判据从「有没有记录」改为「**能不能确认一个正数下界**」：

    | 单篇状态 | `comments_used` | 处理 |
    |---|---|---|
    | `success` | **> 0** | ✅ 计入已知下界 |
    | `success` | **== 0** | ⚠️ **视为无法推断，不计为真实零** |
    | `skipped` / `failed` | 0 | ❌ 不计入下界 |
    | 无对应记录 | — | ❌ 不计入下界 |

    ⚠️ **不得**用「`golden_quotes` / `consensus_claims` 是否非空」来判定真实零 ——
    两者皆空同样可能是历史快照未留下足够来源信息，**不能**证明实际分析数量为零。
    ⚠️ **不得**从历史引文匹配结果重建分析数量 —— 能定位到某条引文
    **不等于**能还原模型当时实际看过多少条评论。

    ⚠️ 部分材料无法推断时，已知材料的下界之和**仍然是整个研究集合的有效下界**
    （未知部分只会让真实值更大，不会更小）→ 不会高估。

    ## `comments_shown` 的一致性保证（审查修正 3）

    复用 `_extract_shown_comment_texts` —— 与 `build_materials_block`
    **共用同一实现** → 统计与实际提供给综合器的条数**结构性一致**，
    不依赖「两份实现恰好相同」。
    """
    by_id = {s.note_id: s for s in singles}
    lower_bound = 0
    has_confirmed = False       # 是否至少一篇能确认**正数**下界
    shown = 0
    seen: Set[str] = set()

    for w in works:
        if w.note_id in seen:      # 唯一 note_id 去重
            continue
        seen.add(w.note_id)

        s = by_id.get(w.note_id)
        # ⚠️ 只有 status == "success" **且** comments_used > 0 才算「可确认的下界」；
        #    success + 0 = 「无法从快照推断」（不是「确认为 0」）；
        #    skipped / failed 的 comments_used=0 是**缺省值**，同样不计入。
        if s is not None and s.status == "success":
            used = int(s.comments_used or 0)
            if used > 0:
                has_confirmed = True
                lower_bound += used

        shown += len(_extract_shown_comment_texts(w))

    return {
        # ⚠️ 无任何可确认的正数下界 → None（不是 0）
        "comments_analyzed_lower_bound": lower_bound if has_confirmed else None,
        "comments_shown": shown,
    }


def build_research_topics_result(
    *,
    findings: Sequence[ResearchFinding],
    summary: str = "",
    keywords: Optional[Sequence[str]] = None,
    total_candidates: int = 0,
    notes_used: int = 0,
    comments_analyzed: int = 0,
    comments_reused: int = 0,
    limitations: Optional[Sequence[str]] = None,
    degraded: Optional[Sequence[str]] = None,
    note_ids_used: Optional[Sequence[str]] = None,
    claims_coverage_state: str = "not_applicable",
    claims_coverage_summary: Optional[Dict[str, int]] = None,
    comments_analyzed_lower_bound: Optional[int] = None,
    comments_shown: Optional[int] = None,
    created_at: str = "",
) -> ResearchTopicsResult:
    """组装 `ResearchTopicsResult`（含能力边界强制披露）。"""
    limit_list = list(limitations or [])
    limit_list.append(
        "本次材料按互动量排序选取，可能偏向热门笔记，不代表领域全貌。"
    )
    limit_list.append(
        "证据可回溯到具体笔记的具体评论文本，但采集层未保留评论归属校验标记，"
        "无法验证评论与笔记的归属关系。"
    )

    # ── summary 两态（审查修正 5）────────────────────────────
    # ✅ 正常 summary：**原样保留**（不裁剪、不改写、不补全）
    # ✅ 空白 summary：明确的无总结提示 + 记录降级
    # ❌ 不重新调用 LLM / 不根据 findings 拼凑 / 不设最低字数阈值
    raw_summary = (summary or "").strip()
    degraded_list = list(degraded or [])
    if raw_summary:
        final_summary = summary or ""
    else:
        final_summary = "本次研究未生成总体概括，请直接查看下方各条研究发现。"
        degraded_list.append("summary_missing:综合未产出总体概括")

    # 顶层 `summary` 的越界检查（审查 J-3 G-3）
    # ⚠️ `summary` 是**全局**范围，不属于任何单条发现 →
    #    命中时写入**全局** `limitations`（方案 A），不重复到每条发现。
    summary_hits = detect_cross_post_overreach_in_fields(
        {"summary": summary or ""},
        declared_note_count=notes_used,
    )
    summary_warning = format_overreach_warning(
        summary_hits, declared_note_count=notes_used
    )
    if summary_warning:
        limit_list.append(summary_warning)

    return ResearchTopicsResult(
        summary=final_summary,
        findings=list(findings),
        scope=ResearchScope(
            keywords=list(keywords or []),
            total_candidates=total_candidates,
            notes_used=notes_used,
            comments_analyzed=comments_analyzed,
            comments_reused=comments_reused,
            # ⚠️ 三态语义（审查修正 1）：None=未记录 / 0=确认为 0 / >0=下界之和
            comments_analyzed_lower_bound=comments_analyzed_lower_bound,
            comments_shown=comments_shown,
            sampling="engagement_order",
            # ⚠️ 恒为 false —— 选题研究**不能**验证采集期评论归属
            evidence_attribution_verified=False,
            evidence_id_dedup_available=False,
            comment_id_available=False,
        ),
        limitations=limit_list,
        degraded=degraded_list,
        note_ids_used=list(note_ids_used or []),
        claims_coverage_state=claims_coverage_state,
        claims_coverage_summary=dict(claims_coverage_summary or {}),
        created_at=created_at,
    )


__all__ = [
    "ValidatedFinding",
    "bundle_to_comments",
    "bundle_to_work",
    "build_materials_block",
    "build_research_topics_result",
    "compute_scope_comment_stats",
    "detect_cross_post_overreach",
    "detect_cross_post_overreach_in_fields",
    "estimate_analyzed_comment_count",
    "format_overreach_warning",
    "locate_excerpt_in_materials",
    "map_to_research_findings",
    "process_synthesis_output",
    "snapshot_to_single",
    "synthesize_findings",
]
