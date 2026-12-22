"""Hybrid 入口专属：v7 单维相关性筛选适配层（阶段四 B）。

定位
----
把 Hybrid 的原始 ``NoteItem`` + ``NoteBundle`` + ``ResearchBrief``
转换为 **v7 已有接口**（``app/services/research/material_gate.py``）所需的输入，
完成：相关性判断 → 互动分档 → 显式 min_* 门槛 → 排序 → 截断，
最后返回**原始 NoteItem 对象的子集**。

设计约束（阶段四 B 已确定的产品规则）
----------------------------------------
1. **所有** raw_notes（互动已知 + 未知）都进入 v7 相关性判断。
2. v7 ``high`` / ``medium`` 保留，``low`` 排除。
3. ``incomplete`` / ``failed`` **不折算为 low**（由 v7 ``select_candidates`` 保证）。
4. 互动数据**不进入** LLM 相关性判断（由 v7 保证：本层只传 brief + 标题 + 正文）。
5. 排序由 v7 ``select_candidates`` 完成，本层**不新增第二套排序规则**。
6. ``unknown`` 不得被当成真实 0。
7. 用户显式设置的 ``min_likes`` / ``min_favorites`` / ``min_comments``
   保留原有硬门槛语义，但**必须在 v7 相关性判断之后、数量截断之前**执行；
   ``unknown`` 不能满足显式数值门槛。
   （阶段四 B.1 修正：门槛先于截断，避免被淘汰的候选占用名额，
   导致后面符合条件的候选无法补位。）
8. 未设置任何 ``min_*`` 时，``unknown`` 可正常入选，排序位于已知互动之后。
9. 数量上限 ``max_n = min(20, target_count)``。
10. 不凑数、不降低 v7 相关性标准。

执行顺序（阶段四 B.1 修正后）
--------------------------
```
全部 raw_notes
  → 逐篇 LLM 相关性判断（v7）
  → 相关性过滤（v7 is_eligible：high/medium 合格；low/incomplete/failed 排除）
  → 显式 min_* 硬门槛（本层；仅作用于相关性合格者）
  → v7 排序 + 数量截断（v7 select_candidates）
  → 回查原始 NoteItem 对象
```

复用边界
--------
本层**只做编排**，不修改 v7 核心：
- ``evaluate_bundle_llm`` —— 相关性判断（走 Bundle 路径，与阶段三 C-1 离线验收一致）
- ``metrics_from_bundle`` —— 互动真值（唯一来源；**不读** ``NoteItem.likes/favorites/comments``）
- ``band_engagement_pool`` —— 池内互动分档
- ``select_candidates`` —— 过滤 + 排序 + 截断

正文来源
--------
使用 **Bundle**（``evaluate_bundle_llm``）而非 ``NoteItem.content``：
阶段三 C-1 离线验收即走 Bundle 路径，正文经 ``sanitize_raw_content`` 清洗，
保持与已验收输入一致。``NoteItem.content`` 是未清洗原文，不使用。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import NoteItem, ResearchBrief
from app.services.note_bundle_store import extract_note_id, load_bundle
from app.services.research.material_gate import (
    INSIGHT_PROMPT_VERSION,
    PROMPT_VERSION,
    GateCandidate,
    MaterialGateEval,
    band_engagement_pool,
    evaluate_bundle_llm,
    is_eligible,
    metrics_from_bundle,
    select_candidates,
)
# ⚠️ 数量硬上限的**唯一权威来源**在中立模块 `material_limits`
#    （采集链 / 选材链 / 写稿交接链共用同一份，避免各链各写一份）。
from app.services.research.material_limits import MAX_SELECTION_CAP

logger = logging.getLogger(__name__)

# 数量硬上限（产品规则 9）—— 常量本体见上方 import（中立模块 `material_limits`）。
# ⚠️ 这里**不再重复定义**，避免「改了一处忘了另一处」。

# 显式 min_* 门槛 → Bundle 互动字段
_GATE_FIELD_ORDER = (
    ("comments", "min_comments"),
    ("likes", "min_likes"),
    ("favorites", "min_favorites"),
)


@dataclass
class SelectorObservation:
    """v7 接入观测（写入 ``budget_used.material_gate``）。"""

    evaluated_count: int = 0
    selected_count: int = 0
    # 阶段六 A6-11：v7 自身入选数（下游打捞合并**前**）。
    # 与 selected_count（最终素材数）区分，避免两个语义混淆。
    v7_selected_count: int = 0
    rejected_count: int = 0
    high_count: int = 0
    medium_count: int = 0
    low_count: int = 0
    incomplete_count: int = 0
    failed_count: int = 0
    over_cap_count: int = 0
    unknown_metrics_count: int = 0
    material_gate_elapsed_sec: float = 0.0
    # 显式 min_* 门槛拒绝数（v7 之后执行）
    gate_rejected_count: int = 0
    # 技术性异常计数
    bundle_missing_count: int = 0
    bundle_error_count: int = 0
    lookup_failed_count: int = 0
    duplicate_url_count: int = 0
    # 全局技术失败（所有 LLM 判断都 failed）—— 不得伪装成"全部不相关"
    all_failed: bool = False
    # 门槛配置快照
    min_likes: int = 0
    min_favorites: int = 0
    min_comments: int = 0
    max_n: int = MAX_SELECTION_CAP
    target_count: int = 0
    # ⚠️ 模块 C · P2 · 2.8：prompt 版本号**按研究路径**取值 ——
    #    洞察路径用的是**另一个 prompt 文件** ⇒ 版本号必须能区分，
    #    否则观测里会看到「洞察筛选被记成创作 prompt 版本」。
    # ⚠️ 创作路径 ⇒ 仍是 `PROMPT_VERSION`（**逐字节不变**）。
    prompt_version: str = PROMPT_VERSION
    per_note_elapsed_ms: List[Dict[str, Any]] = field(default_factory=list)
    rejects: List[Dict[str, Any]] = field(default_factory=list)
    selected: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "evaluated_count": self.evaluated_count,
            "selected_count": self.selected_count,
            "v7_selected_count": self.v7_selected_count,
            "rejected_count": self.rejected_count,
            "high_count": self.high_count,
            "medium_count": self.medium_count,
            "low_count": self.low_count,
            "incomplete_count": self.incomplete_count,
            "failed_count": self.failed_count,
            "over_cap_count": self.over_cap_count,
            "unknown_metrics_count": self.unknown_metrics_count,
            "material_gate_elapsed_sec": self.material_gate_elapsed_sec,
            "gate_rejected_count": self.gate_rejected_count,
            "bundle_missing_count": self.bundle_missing_count,
            "bundle_error_count": self.bundle_error_count,
            "lookup_failed_count": self.lookup_failed_count,
            "duplicate_url_count": self.duplicate_url_count,
            "all_failed": self.all_failed,
            "min_likes": self.min_likes,
            "min_favorites": self.min_favorites,
            "min_comments": self.min_comments,
            "max_n": self.max_n,
            "target_count": self.target_count,
            "prompt_version": self.prompt_version,
            "per_note_elapsed_ms": list(self.per_note_elapsed_ms),
            "rejects": list(self.rejects),
            "selected": list(self.selected),
        }


@dataclass
class SelectorResult:
    """筛选结果：原始 NoteItem 对象子集 + 观测。"""

    notes: List[NoteItem] = field(default_factory=list)
    observation: SelectorObservation = field(default_factory=SelectorObservation)
    # 阶段六 A6-11：下游打捞候选（v7 已判 low、但场景有价值的高互动帖）
    downstream_candidates: List[Any] = field(default_factory=list)
    downstream_observation: Dict[str, Any] = field(default_factory=dict)


def _resolve_max_n(target_count: Optional[int]) -> int:
    """产品规则 9：``max_n = min(20, target_count)``。

    ``SearchCrawlRequest.target_count`` 为 ``Field(20, ge=1)``，
    因此调用方传入的值恒 ≥ 1。此处仅做防御性下限保护，
    不放宽也不绕过 schema 校验。
    """
    try:
        tc = int(target_count) if target_count is not None else MAX_SELECTION_CAP
    except (TypeError, ValueError):
        tc = MAX_SELECTION_CAP
    if tc < 1:
        tc = 1
    return max(0, min(MAX_SELECTION_CAP, tc))


def _bundle_metrics(bundle) -> Dict[str, Optional[int]]:
    """Bundle → 互动三值（``None`` = unknown）。

    直接复用 v7 ``metrics_from_bundle``，其语义为：
    - ``metrics_known is False`` → 三项均 ``None``（不当作真实 0）
    - ``metrics_known is None``（历史 Bundle）→ 按数值处理（保持旧行为）
    """
    return metrics_from_bundle(bundle)


def _apply_explicit_gates(
    metrics: Dict[str, Optional[int]],
    *,
    min_likes: int,
    min_favorites: int,
    min_comments: int,
) -> Optional[str]:
    """显式 ``min_*`` 硬门槛（产品规则 7）。

    语义等价于 DeepRank ``reject_reason`` 的比较方式
    （``deeprank.py`` L244-248：``note.comments < min_comments`` 等），
    但数据来源改为 **Bundle**，且 ``None``（unknown）**不能**满足门槛。

    返回拒绝原因字符串；``None`` 表示通过。
    """
    gates = {
        "comments": (min_comments, "评论"),
        "likes": (min_likes, "点赞"),
        "favorites": (min_favorites, "收藏"),
    }
    for field_name, (threshold, label) in gates.items():
        if not threshold or threshold <= 0:
            continue
        value = metrics.get(field_name)
        if value is None:
            # unknown 不能满足显式数值门槛；也不得当成 0
            return f"{label}未知<{threshold}"
        if int(value) < int(threshold):
            return f"{label}{int(value)}<{int(threshold)}"
    return None


def select_by_v7(
    notes: Sequence[NoteItem],
    *,
    brief: ResearchBrief,
    ranked_order: Optional[Sequence[str]] = None,
    target_count: Optional[int] = None,
    min_likes: int = 0,
    min_favorites: int = 0,
    min_comments: int = 0,
    enable_downstream: bool = False,
    invoke_fn=None,
    downstream_invoke_fn=None,
    research_path: Optional[str] = None,
) -> SelectorResult:
    """用 v7 单维相关性筛选 Hybrid 候选，返回**原始 NoteItem 对象**子集。

    参数
    ----
    notes
        原始候选（``List[NoteItem]``）。**全部**参与相关性判断，
        含互动未知的候选。
    brief
        ``ResearchBrief``，提供 ``task_goal`` / ``content_angle`` 等。
    ranked_order
        Round-robin 后的候选 URL 序列（产品规则 5 的第 3 排序键来源）。
        显式传入以避免依赖 ``notes`` 当前顺序恰好与 Round-robin 同序。
        缺省时退化为 ``notes`` 自身顺序。
    target_count
        用户目标数量；``max_n = min(20, target_count)``。
    min_likes / min_favorites / min_comments
        用户显式设置的互动门槛；在相关性判断**之后**执行。
    enable_downstream
        阶段六 A6-11：是否启用**下游打捞通道**。
        开启后，对 v7 判 ``low`` 且互动量达标的候选再做一次独立语义判断
        （场景指向性 + 可追问线索），产出 ``downstream_candidates``。
        **默认关闭** —— 不影响 v7 的任何结论，主通道入选集合完全不变。
    invoke_fn
        LLM 调用注入点（测试用；``None`` 时走真实 LLM）。
    downstream_invoke_fn
        下游通道的 LLM 调用注入点（测试用）。
    research_path
        ⚠️ 模块 C · P2 · 2.4：研究路径。``"insight"`` ⇒ 换用洞察筛选 prompt
        （对标物 = 研究问题 + 主题范围）。
        ⚠️ 缺省（``None``）⇒ **创作行为逐字节不变**。
    """
    obs = SelectorObservation(
        min_likes=int(min_likes or 0),
        min_favorites=int(min_favorites or 0),
        min_comments=int(min_comments or 0),
        target_count=int(target_count or 0),
        max_n=_resolve_max_n(target_count),
        # ⚠️ 模块 C · P2 · 2.8：**按路径**记录 prompt 版本。
        # ⚠️ 创作路径 ⇒ `PROMPT_VERSION`（与改造前逐字节相同）。
        prompt_version=(
            INSIGHT_PROMPT_VERSION
            if str(research_path or "").strip().lower() == "insight"
            else PROMPT_VERSION
        ),
    )
    t0 = time.perf_counter()

    # ── 1. 建立 URL → 原 NoteItem 映射（回查用；不复制、不重建）────────────
    # G3：用原始 url 建立映射
    url_to_note: Dict[str, NoteItem] = {}
    for n in notes:
        url = (n.url or "").strip()
        if not url:
            obs.lookup_failed_count += 1  # 无 URL → 无法回查
            continue
        if url in url_to_note:
            obs.duplicate_url_count += 1
            continue
        url_to_note[url] = n

    # ── 2. stage_a_order：显式按 Round-robin 后序编号（G2）───────────────────
    order_by_url: Dict[str, int] = {}
    if ranked_order:
        pos = 0
        for url in ranked_order:
            u = (url or "").strip()
            if not u or u in order_by_url:
                continue
            order_by_url[u] = pos
            pos += 1
    # 未出现在 ranked_order 里的候选（如正文采集失败导致的部分），
    # 仍保留其在原始 ranked 序列中的位置关系 —— 排在其后。
    fallback_pos = len(order_by_url)

    # ── 3. 逐篇装载 Bundle + 互动三值 ──────────────────────────────────────
    bundles: Dict[str, Any] = {}
    metric_rows: List[Dict[str, Optional[int]]] = []
    url_list: List[str] = []
    order_list: List[int] = []

    for url, note in url_to_note.items():
        nid = extract_note_id(url, fallback="")
        bundle = None
        try:
            if nid and nid != "unknown":
                bundle = load_bundle(nid)
        except Exception as e:  # Bundle 读取异常 → 记录，不中断整批
            obs.bundle_error_count += 1
            logger.warning("material_gate bundle load failed url=%s err=%s", url, e)
            bundle = None
        if bundle is None:
            obs.bundle_missing_count += 1
            # Bundle 缺失 → 互动三项 None（unknown）；正文仍可用 NoteItem 的兜底？
            # 产品决策：v7 输入走 Bundle；Bundle 缺失时该候选无法做 v7 判断，
            # 按 incomplete 处理（正文不足以判断），不伪装成 low。
            m = {"likes": None, "collects": None, "comments": None}
        else:
            bundles[url] = bundle
            m = _bundle_metrics(bundle)
            if all(v is None for v in m.values()):
                obs.unknown_metrics_count += 1

        url_list.append(url)
        metric_rows.append(m)
        if url in order_by_url:
            order_list.append(order_by_url[url])
        else:
            order_list.append(fallback_pos)
            fallback_pos += 1

    # ── 4. 互动分档（v7 提供；不自行重算阈值）────────────────────────────
    bands = band_engagement_pool(metric_rows)

    # ── 5. 逐篇 LLM 相关性判断（v7 提供；串行）─────────────────────────────
    candidates: List[GateCandidate] = []
    per_note: List[Dict[str, Any]] = []

    for i, url in enumerate(url_list):
        note = url_to_note[url]
        bundle = bundles.get(url)
        t_note = time.perf_counter()
        if bundle is None:
            ev = MaterialGateEval(
                note_id=extract_note_id(url, fallback=""),
                status="incomplete",
                error="bundle_missing",
                model="",
            )
        else:
            try:
                ev = evaluate_bundle_llm(
                    brief, bundle, invoke_fn=invoke_fn, research_path=research_path
                )
            except Exception as e:
                logger.warning("material_gate LLM failed url=%s err=%s", url, e)
                ev = MaterialGateEval(
                    note_id=extract_note_id(url, fallback=""),
                    status="failed",
                    error=str(e),
                    model="",
                )
        elapsed_ms = round((time.perf_counter() - t_note) * 1000, 1)
        per_note.append(
            {
                "url": url,
                "note_id": extract_note_id(url, fallback=""),
                "status": ev.status,
                "direction_level": ev.direction_level,
                # 阶段六 A6-9：v7 的判定理由与依据原文**首次落盘**。
                # 此前只有 status/level，导致「为什么判 low」只能靠人工重读正文反推
                # （A6-8b 为核查 incomplete 归因，被迫重新调 39 次 LLM 复现）。
                # reason/evidence 由 v7 的 MaterialGateEval 直接提供，无额外成本。
                "reason": (ev.reason or "")[:500],
                "evidence": (ev.evidence or "")[:500],
                "error": (ev.error or "")[:300],
                "elapsed_ms": elapsed_ms,
            }
        )
        obs.evaluated_count += 1
        if ev.status == "ok":
            if ev.direction_level == "high":
                obs.high_count += 1
            elif ev.direction_level == "medium":
                obs.medium_count += 1
            elif ev.direction_level == "low":
                obs.low_count += 1
        elif ev.status == "incomplete":
            obs.incomplete_count += 1
        elif ev.status == "failed":
            obs.failed_count += 1

        candidates.append(
            GateCandidate(
                note_id=extract_note_id(url, fallback=""),
                stage_a_order=order_list[i],
                eval=ev,
                engagement=bands[i],
                title=note.title or "",
                url=url,
            )
        )

    obs.per_note_elapsed_ms = per_note

    # 全部 LLM 判断都技术失败 → 不得伪装成"所有笔记都不相关"
    if obs.evaluated_count > 0 and obs.failed_count == obs.evaluated_count:
        obs.all_failed = True

    # ── 6. 显式 min_* 硬门槛（在相关性判断之后、数量截断之前）────────────
    # 阶段四 B.1 修正：门槛必须**先于**数量截断执行，
    # 否则被门槛淘汰的候选会占用 target_count 名额，
    # 后面符合条件的候选无法补位（例：target_count=3，前 3 篇不达标、
    # 第 4~6 篇达标 → 旧顺序会得到 0 篇）。
    #
    # 顺序：LLM 判断 → 相关性过滤 → min_* 门槛 → v7 排序 → 数量截断。
    #
    # 门槛只作用于**通过相关性条件**的候选：
    # low / incomplete / failed 不参与门槛（也不计入 gate_rejected_count）。
    # 相关性判定复用 v7 自己的 is_eligible()，不重新实现。
    eligible: List[GateCandidate] = []
    ineligible: List[GateCandidate] = []
    gate_rejects: List[Dict[str, Any]] = []
    for i, c in enumerate(candidates):
        if not is_eligible(c.eval):
            ineligible.append(c)  # low / incomplete / failed → 不执行门槛
            continue
        m = metric_rows[i] if i < len(metric_rows) else {
            "likes": None, "collects": None, "comments": None,
        }
        reason = _apply_explicit_gates(
            m,
            min_likes=obs.min_likes,
            min_favorites=obs.min_favorites,
            min_comments=obs.min_comments,
        )
        if reason:
            obs.gate_rejected_count += 1
            gate_rejects.append(
                {
                    "note_id": c.note_id,
                    "reason": "engagement_gate",
                    "detail": reason,
                    "stage_a_order": c.stage_a_order,
                }
            )
            continue
        eligible.append(c)

    # ── 7. v7 排序 + 数量截断（v7 提供，唯一排序实现）─────────────────────
    # 只把**已通过相关性与 min_* 门槛**的候选交给 v7，
    # 让 v7 完成互动分档排序、相关性排序、stage_a_order 排序与最终截断。
    result = select_candidates(eligible, max_n=obs.max_n)

    # over_cap 统计：只统计**通过相关性与 min_* 条件后**仍超过数量上限的候选
    for r in result.rejected:
        if r.get("reason") == "over_cap":
            obs.over_cap_count += 1

    # 相关性未通过者的拒绝原因仍由 v7 产生（irrelevant / eval_incomplete / eval_failed）。
    # 这里单独跑一次 v7 判定**只为采集拒绝原因**，不参与入选
    # （max_n=0 → v7 不会选中任何候选，只产出 rejected 明细）。
    v7_ineligible_rejects: List[Dict[str, Any]] = []
    if ineligible:
        v7_ineligible_rejects = list(
            select_candidates(ineligible, max_n=0).rejected
        )

    # 合并拒绝原因：v7 的（irrelevant / eval_* / over_cap）+ 门槛拒绝（engagement_gate）
    all_rejects: List[Dict[str, Any]] = (
        list(result.rejected) + v7_ineligible_rejects + gate_rejects
    )

    # ── 8. 回查原始 NoteItem 对象（G3：不复制、不重建）─────────────────────
    selected_notes: List[NoteItem] = []
    seen: set = set()
    for c in result.selected:
        original = url_to_note.get(c.url)
        if original is None:
            obs.lookup_failed_count += 1
            continue
        if id(original) in seen:
            obs.lookup_failed_count += 1
            continue
        seen.add(id(original))
        selected_notes.append(original)

    obs.selected_count = len(selected_notes)
    obs.rejected_count = len(all_rejects)
    obs.material_gate_elapsed_sec = round(time.perf_counter() - t0, 3)

    # 阶段六 A6-11：先记下 **v7 自己的**入选数，再由下游合并后的总数覆盖。
    # 不区分会让「v7 入选多少」与「最终素材多少」两个语义混在一起，
    # 验收时无法分辨下游到底加了多少。
    v7_selected_count = len(selected_notes)

    obs.selected = [
        {
            "url": c.url,
            "note_id": c.note_id,
            "stage_a_order": c.stage_a_order,
            "direction_level": c.eval.direction_level,
            "engagement_overall": c.engagement.overall_level,
            "title": (c.title or "")[:80],
        }
        for c in result.selected
    ]
    obs.rejects = all_rejects

    # ── 9. 下游打捞通道（阶段六 A6-11）────────────────────────────────────
    # 在 v7 判 low 且互动量达标的候选中，再做一次独立的语义判断
    # （场景指向性 + 可追问线索），捞回有价值但被 v7 单维判据排除的素材。
    #
    # 边界（严格遵守）：
    #   · **不改动 v7 的任何结论** —— v7 入选集合完全不受影响；
    #   · 下游候选**不占用** v7 的名额，只是附加；
    #   · 判据全部来自 brief，**不含题材词**（泛化）。
    downstream_candidates: List[Any] = []
    downstream_obs: Dict[str, Any] = {}
    if enable_downstream:
        try:
            from app.services.research.downstream_salvage import (
                select_downstream_candidates,
            )

            low_ids = [
                c.note_id
                for c in candidates
                if c.eval.status == "ok" and c.eval.direction_level == "low"
            ]
            eng_by_id = {
                c.note_id: c.engagement.overall_level for c in candidates
            }
            comments_by_id = {
                c.note_id: c.engagement.comments_value for c in candidates
            }
            likes_by_id = {
                c.note_id: c.engagement.likes_value for c in candidates
            }
            bundle_list = [bundles[u] for u in url_list if u in bundles]
            salv = select_downstream_candidates(
                brief=brief,
                bundles=bundle_list,
                v7_low_note_ids=low_ids,
                engagement_overall_by_id=eng_by_id,
                comments_by_id=comments_by_id,
                likes_by_id=likes_by_id,
                invoke_fn=downstream_invoke_fn,
            )
            downstream_candidates = list(salv.candidates)
            downstream_obs = salv.observation.to_dict()
        except Exception as e:
            logger.warning("downstream salvage failed: %s", e)
            downstream_obs = {"error": f"{type(e).__name__}: {e}"[:300]}

    # ── 10. 下游候选并入入选集合（A6-11）─────────────────────────────────
    # 规则：
    #   · v7 入选的笔记**全部保留**（一条不删）；
    #   · 下游候选只在**主通道未满 max_n** 时按互动量降序补足空位；
    #   · 主通道已满 → 下游不占用任何名额（v7 语义完全不变）；
    #   · 按 url 去重。
    if downstream_candidates:
        from app.services.research.downstream_salvage import merge_downstream

        before = len(selected_notes)
        selected_notes = merge_downstream(
            main_candidates=selected_notes,
            downstream_candidates=downstream_candidates,
            max_n=obs.max_n,
            url_to_note=url_to_note,
        )
        added = len(selected_notes) - before
        downstream_obs["merged_into_selection"] = added
        downstream_obs["selection_before"] = before
        downstream_obs["selection_after"] = len(selected_notes)
        downstream_obs["max_n"] = obs.max_n
        if added:
            logger.info(
                "downstream salvage merged %d notes into selection (%d → %d)",
                added, before, len(selected_notes),
            )

    obs.selected_count = len(selected_notes)
    # v7 自身入选数（下游合并前）—— 与最终素材数区分开
    obs.v7_selected_count = v7_selected_count
    # selected 明细也要反映下游新增（否则观测与实际入选数不一致）
    if downstream_candidates:
        _main_urls = {c["url"] for c in obs.selected}
        for dc in downstream_candidates:
            if dc.url in _main_urls:
                continue
            obs.selected.append(
                {
                    "url": dc.url,
                    "note_id": dc.note_id,
                    "stage_a_order": -1,
                    "direction_level": "low",
                    "engagement_overall": dc.engagement_overall,
                    "title": (dc.title or "")[:80],
                    "source": "downstream_salvage",
                }
            )

    return SelectorResult(
        notes=selected_notes,
        observation=obs,
        downstream_candidates=downstream_candidates,
        downstream_observation=downstream_obs,
    )
