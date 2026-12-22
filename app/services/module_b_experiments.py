"""创作实验建议生成。

输入：Stage 2 的账号级综合结果（内容方向 + 方向级需求 + 跨方向共同需求）。
输出：可执行、可验证的创作实验建议（`CreationExperiment`）。

核心设计立场
------------
1. **不一对一转换。**
   需求先聚类合并（同义需求 → 一条需求簇），再按优先级筛选，
   最后按上限截断。否则 25 条方向级需求会产出 25 条建议，
   既冗余又稀释重点。

2. **方向作用域硬约束。**
   - 方向级实验：来源必须是 `level=direction` 的需求，
     作用域固定为该需求所属的**单一**方向。
   - 账号级实验：来源必须是 `level=cross_direction` 的需求。
   二者不得互串。程序按 `level` 判定，**不采信 LLM 自述**。

3. **置信度程序判定。**
   依据证据覆盖作品数、是否跨方向共同、反证数量 → low/medium/high。
   LLM 自述 `high` 也不改判（沿用 `_need_level` 同款做法）。

4. **证据必须可回指。**
   实验证据取自需求已核验的 `supporting_evidence`，
   重新过 `verify_evidence_list`；不在原文中的摘录 → 拒收，
   该实验不生成。

5. **LLM 只负责措辞。**
   `hypothesis` / `change_plan` / `pass_condition` / `title` 由 LLM 写；
   方向归属、置信度、证据、字段完整性、指标口径全部由程序判定。

6. **证据不足时允许不生成。**
   在 `diagnostics` 中写明原因，不用泛泛建议补位。
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from app.models.module_b_analysis import (
    EvidenceRef,
    ModuleBAnalysisRun,
    ReaderNeed,
)
from app.models.module_b_experiment import (
    CreationExperiment,
    MetricState,
    ObservationMetric,
)
from app.models.own_account import AccountPerformanceDataset, OwnWorkRecord
from app.services.module_b_evidence import verify_evidence_list
from app.services.module_b_experiment_metrics import (
    CORPUS_WINDOW,
    SYNTHETIC_NOTICE,
    build_metric_plan,
    evaluate_metric_state,
    is_simulation_mode,
)

# 数量上限（防止建议泛滥）
MAX_DIRECTION_EXPERIMENTS = 4
MAX_ACCOUNT_EXPERIMENTS = 3

# 需求聚类的 Jaccard 阈值
CLUSTER_JACCARD = 0.35

# 独立生成实验所需的最低作品覆盖
MIN_WORK_COVERAGE = 2

# 单条实验最多保留的支持证据
_MAX_SUPPORTS = 8
_MAX_COUNTERS = 4

# 泛化措辞黑名单（命中即判不合格）
_GENERIC_PHRASES = (
    "增加深度",
    "提高互动",
    "提升互动",
    "优化内容",
    "多做细节",
    "更加丰富",
    "更高质量",
    "内容更优质",
    "增强吸引力",
    "扩大受众",
    "提高质量",
    "深入浅出",
    "干货满满",
)

# 率/转化率禁用词（口径纪律：无有效分母时不得出现）
_RATE_WORDS = ("转化率", "互动率", "点击率", "阅读率", "收藏率", "评论率", "涨粉率")

# 率表述的常见句式（用于识别「把数量说成率」）
_RATE_CLAIM_PATTERNS = (
    re.compile(r"率\s*(提升|上升|提高|下降|降低|高于|低于)"),
    re.compile(r"(提升|上升|提高|下降|降低)\S{0,4}率"),
    re.compile(r"率\s*(达到|不低于|不低于|超过|高于)"),
)


def _has_ratio_word(text: str) -> bool:
    return any(w in (text or "") for w in _RATE_WORDS)


_EXPERIMENT_PROMPT = Path("app/prompts/module_b_experiment_prompt.txt")


class _ExperimentLLMOut(BaseModel):
    experiments: List[Dict[str, Any]] = Field(default_factory=list)
    insufficient_reason: str = ""


# ─────────────────────────── 文本工具 ───────────────────────────

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_STOP_CHARS = set("的了是在和与也都就都很更最我你他她它这那有没不吗吧啊呀哦嗯")


def _normalize(text: str) -> str:
    return "".join(ch for ch in (text or "") if ch not in _STOP_CHARS).lower()


def _tokens(text: str) -> Set[str]:
    """轻量词元：中文连续片段切 2-gram + 英文/数字词。"""
    s = (text or "").strip()
    if not s:
        return set()
    out: Set[str] = set()
    for seg in _CJK_RE.findall(s):
        if len(seg) == 1:
            continue
        for i in range(len(seg) - 1):
            out.add(seg[i : i + 2])
    for word in re.findall(r"[a-zA-Z0-9]+", s):
        out.add(word.lower())
    return out


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a) + len(b) - inter)


def _contains_generic(text: str) -> Optional[str]:
    for p in _GENERIC_PHRASES:
        if p in (text or ""):
            return p
    return None


def _rate_violation(text: str) -> Optional[str]:
    """检查是否把数量说成率（口径纪律）。

    只在指标口径缺失时判违规；调用方需配合 caliber 判断。
    """
    for w in _RATE_WORDS:
        if w in (text or ""):
            return w
    for pat in _RATE_CLAIM_PATTERNS:
        if pat.search(text or ""):
            return pat.pattern
    return None


def _has_ratio_word(text: str) -> bool:
    return any(w in (text or "") for w in _RATE_WORDS)


# ─────────────────────────── 需求聚类 ───────────────────────────

class _NeedCluster:
    """一个需求簇：同义需求合并后的集合。"""

    def __init__(self, need: ReaderNeed):
        self.needs: List[ReaderNeed] = [need]
        self.tokens = _tokens(need.description)

    @property
    def representative(self) -> ReaderNeed:
        return max(self.needs, key=lambda n: (n.work_coverage, n.support_count))

    @property
    def scope_level(self) -> str:
        return self.representative.level

    @property
    def direction_ids(self) -> List[str]:
        return list(self.representative.direction_ids or [])

    @property
    def direction_names(self) -> List[str]:
        return list(self.representative.direction_names or [])

    @property
    def work_coverage(self) -> int:
        return self.representative.work_coverage

    def merge(self, need: ReaderNeed) -> None:
        self.needs.append(need)
        self.tokens |= _tokens(need.description)


def _cluster_needs(needs: Sequence[ReaderNeed]) -> List[_NeedCluster]:
    """同作用域内按词元 Jaccard + 同 signal_type 聚类。

    跨方向簇与方向级簇**分开聚类**，不互相合并。
    """
    clusters: List[_NeedCluster] = []
    for need in needs:
        if not (need.description or "").strip():
            continue
        toks = _tokens(need.description)
        if not toks:
            continue
        placed = False
        for c in clusters:
            if c.scope_level != need.level:
                continue
            if c.representative.signal_type != need.signal_type:
                continue
            if set(c.direction_ids or []) != set(need.direction_ids or []):
                continue
            if _jaccard(toks, c.tokens) >= CLUSTER_JACCARD:
                c.merge(need)
                placed = True
                break
        if not placed:
            clusters.append(_NeedCluster(need))
    return clusters


# ─────────────────────────── 优先级 ───────────────────────────

def _priority(cluster: _NeedCluster) -> Tuple[float, str]:
    """程序计算优先级得分与依据。"""
    rep = cluster.representative
    score = 0.0
    reasons: List[str] = []

    cov = float(rep.work_coverage)
    score += min(cov, 8.0) * 2.0
    reasons.append(f"证据覆盖 {rep.work_coverage} 篇作品")

    if rep.level == "cross_direction":
        score += 6.0
        reasons.append("跨方向共同需求（账号层面）")
    elif rep.level == "direction":
        score += 2.0
        reasons.append("方向级需求")

    if rep.confidence == "high":
        score += 4.0
        reasons.append("置信度 high")
    elif rep.confidence == "medium":
        score += 2.0
        reasons.append("置信度 medium")
    else:
        score -= 2.0
        reasons.append("置信度 low")

    if rep.has_counter_evidence:
        score -= 2.0
        reasons.append("存在反证")

    if len(cluster.needs) > 1:
        score += 1.5
        reasons.append(f"合并 {len(cluster.needs)} 条同义需求")

    return round(score, 2), "；".join(reasons)


# ─────────────────────────── 置信度（程序判定）───────────────────────────

def _confidence_for(
    *,
    work_coverage: int,
    is_cross_direction: bool,
    counter_count: int,
) -> Tuple[str, str]:
    if work_coverage <= 0:
        return "unknown", "无可核验证据"
    if work_coverage == 1:
        return "low", f"证据仅覆盖 1 篇作品（孤立信号，不构成规律）"
    if is_cross_direction:
        if work_coverage >= 5 and counter_count == 0:
            return "high", f"证据跨 ≥2 个内容方向且覆盖 {work_coverage} 篇作品，无反证"
        if work_coverage >= 3 and counter_count <= 2:
            return "medium", f"证据跨 ≥2 个内容方向，覆盖 {work_coverage} 篇作品"
        return "low", f"跨方向证据覆盖 {work_coverage} 篇作品，反证 {counter_count} 条"
    if work_coverage >= 4 and counter_count == 0:
        return "medium", f"方向内证据覆盖 {work_coverage} 篇作品，无反证"
    if work_coverage >= 2:
        return "low", f"方向内证据覆盖 {work_coverage} 篇作品"
    return "unknown", "证据不足"


# ─────────────────────────── LLM 生成 ───────────────────────────

def _load_prompt() -> str:
    return _EXPERIMENT_PROMPT.read_text(encoding="utf-8")


def _invoke_llm(payload: Dict[str, Any]) -> _ExperimentLLMOut:
    from langchain_core.output_parsers import PydanticOutputParser
    from langchain_core.prompts import ChatPromptTemplate

    from app.services.module_b_llm import build_llm

    parser = PydanticOutputParser(pydantic_object=_ExperimentLLMOut)
    prompt = ChatPromptTemplate.from_template(_load_prompt())
    chain = prompt | build_llm(temperature=0.25) | parser
    return chain.invoke({**payload, "format_instructions": parser.get_format_instructions()})


def _cluster_block(
    clusters: Sequence[_NeedCluster],
    *,
    stat_window: str = "",
) -> str:
    parts: List[str] = []
    for i, c in enumerate(clusters):
        rep = c.representative
        dirs = "、".join(c.direction_names or []) or "（账号级）"
        ev = "；".join(
            f"[{e.note_id}] {e.excerpt}" for e in (rep.supporting_evidence or [])[:4]
        )
        parts.append(
            f"### 簇{i + 1}\n"
            f"作用域：{'账号级' if c.scope_level == 'cross_direction' else '方向级'}\n"
            f"适用方向：{dirs}\n"
            f"读者需求：{rep.description}\n"
            f"信号类别：{rep.signal_type}\n"
            f"覆盖作品数：{rep.work_coverage}\n"
            f"置信度：{rep.confidence}\n"
            f"基线统计窗口：{stat_window or '未声明'}\n"
            f"证据摘录：\n{ev or '（无）'}\n"
        )
    return "\n".join(parts)


def _llm_generate(
    clusters: Sequence[_NeedCluster],
    *,
    scope_note_ids: Set[str],
    direction_hint: str,
    stat_window: str = "",
) -> Dict[int, Dict[str, Any]]:
    """调用 LLM 生成实验措辞。返回 {簇索引: 结果}。

    LLM 失败或输出不可用时返回空 dict（由调用方回退到程序化模板）。
    """
    if not clusters:
        return {}
    try:
        out = _invoke_llm(
            {
                "cluster_block": _cluster_block(clusters, stat_window=stat_window),
                "direction_hint": direction_hint,
                "scope_note_ids": "、".join(sorted(scope_note_ids)),
            }
        )
    except Exception:
        return {}

    mapped: Dict[int, Dict[str, Any]] = {}
    for i, row in enumerate(out.experiments or []):
        if not isinstance(row, dict):
            continue
        idx = row.get("cluster_index")
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            continue
        if 1 <= idx <= len(clusters):
            mapped[idx - 1] = row
    return mapped


# ─────────────────────────── 程序化回退措辞 ───────────────────────────

def _fallback_wording(cluster: _NeedCluster, scope_level: str = "direction") -> Dict[str, str]:
    """LLM 不可用时的程序化措辞（诚实、不泛化）。"""
    rep = cluster.representative
    if scope_level == "account":
        scope_txt = "账号整体"
        scope_desc = "账号整体（基于跨方向共同需求）"
    else:
        dirs = "、".join(cluster.direction_names or []) or "该方向"
        scope_txt = f"「{dirs}」方向"
        scope_desc = f"「{dirs}」方向"
    need = (rep.description or "").strip()
    return {
        "title": f"{scope_txt}：针对「{need[:24]}」的下一篇调整",
        "hypothesis": (
            f"在{scope_desc}中，针对「{need[:60]}」做一次针对性内容调整后，"
            "该类读者反馈的出现篇数会不少于本次基线。"
            "（此为待验证假设，非结论。）"
        ),
        "change_plan": (
            f"下一篇{scope_desc}作品：在选题与正文结构中显式回应「{need[:40]}」，"
            "并在正文或结尾给出该问题的具体答案或指引。"
        ),
        "pass_condition": (
            "下一次同方向作品发布后，该类信号的出现篇数不低于本次基线，"
            "且评论区出现对应具体提问（不是泛泛点赞）。"
        ),
        "fail_condition": (
            "该类信号的出现篇数少于本次基线，或评论区未出现对应具体提问，"
            "则判定本次假设不成立，不应升格为账号规律。"
        ),
    }


# ─────────────────────────── 跨方向守卫 ───────────────────────────

def _directions_of_note_ids(
    run: ModuleBAnalysisRun,
    note_ids: Set[str],
) -> Dict[str, Set[str]]:
    """按 `ContentDirection.note_ids` 反查：作品 → 所属方向 ID 集合。

    只用 Stage 2 已产出的方向归属，**不采信** `ReaderNeed.direction_ids`、
    `supporting_note_ids` 或 LLM 自述。

    返回 {direction_id: {note_id, ...}}，只含确实覆盖到证据作品的方向。
    """
    synthesis = run.account_synthesis
    out: Dict[str, Set[str]] = {}
    if synthesis is None:
        return out
    for d in synthesis.content_directions or []:
        hit = {nid for nid in (d.note_ids or []) if nid in note_ids}
        if hit:
            out[d.direction_id] = hit
    return out


def _cross_direction_evidence_ok(
    run: ModuleBAnalysisRun,
    supports: Sequence[EvidenceRef],
) -> Tuple[bool, str, List[str]]:
    """校验账号级实验的证据是否**实际**横跨 ≥2 个内容方向。

    规则（按验收要求）：
    1. 只看已通过证据核验的 `supporting_evidence` 的 note_id。
    2. 按 `ContentDirection.note_ids` 反查每个证据作品所属方向。
    3. 必须存在 **≥2 个不同作品**，分别提供 **不同方向** 的证据：
       即存在 (作品A, 方向X) 与 (作品B, 方向Y)，满足 A ≠ B 且 X ≠ Y。
    4. **单篇作品同时属于多个方向，不得单独满足跨方向证据条件**
       —— 因为只有 1 篇证据作品时，无论它归属几个方向都判为不满足。
    5. **不采信** `ReaderNeed.direction_ids` / `supporting_note_ids` / LLM 自述。
    """
    note_ids = {e.note_id for e in supports if e.verified}
    dir_map = _directions_of_note_ids(run, note_ids)

    # (作品, 方向) 证据对
    pairs: List[Tuple[str, str]] = []
    for did, works in dir_map.items():
        for nid in works:
            pairs.append((nid, did))

    # 找两组：不同作品 + 不同方向
    found: Optional[Tuple[Tuple[str, str], Tuple[str, str]]] = None
    for i in range(len(pairs)):
        for j in range(i + 1, len(pairs)):
            (wa, da), (wb, db) = pairs[i], pairs[j]
            if wa != wb and da != db:
                found = ((wa, da), (wb, db))
                break
        if found:
            break

    covered_dirs = sorted(dir_map.keys())
    if found:
        (wa, da), (wb, db) = found
        detail = (
            f"作品 {wa}（方向 {da}）与作品 {wb}（方向 {db}）"
            f"分别提供证据，共覆盖 {len(covered_dirs)} 个方向"
        )
        return True, detail, covered_dirs

    if not dir_map:
        reason = (
            "账号级实验被拒收：跨方向证据不足 —— "
            "证据作品未落入任何已识别的内容方向"
            f"（证据作品 {sorted(note_ids)}），无法证明跨方向"
        )
    elif len(note_ids) < 2:
        reason = (
            "账号级实验被拒收：跨方向证据不足 —— "
            f"核验后仅剩 {len(note_ids)} 篇证据作品（{sorted(note_ids)}），"
            "单篇作品即使归属多个方向也不满足跨方向证据条件"
        )
    else:
        reason = (
            "账号级实验被拒收：跨方向证据不足 —— "
            f"证据实际只覆盖 {len(covered_dirs)} 个内容方向（{covered_dirs}），"
            "且无 ≥2 篇不同作品分别提供不同方向的证据"
        )
    return False, reason, covered_dirs


# ─────────────────────────── 主入口 ───────────────────────────

def build_experiments(
    run: ModuleBAnalysisRun,
    ds: AccountPerformanceDataset,
    *,
    mode: str = "official",
    now: str = "",
    use_llm: bool = True,
) -> Tuple[List[CreationExperiment], List[str]]:
    """从 Stage 2 结果生成创作实验建议。

    返回 (实验列表, 诊断信息)。

    `use_llm=False` 时不调用 LLM，全部措辞走程序化模板
    （UNIT 测试用；正式调用保持默认 True）。
    """
    diagnostics: List[str] = []
    synthesis = run.account_synthesis
    if synthesis is None:
        return [], ["account_synthesis_missing: 无账号级综合结果，无法生成实验建议"]

    direction_needs = list(synthesis.direction_needs or [])
    cross_needs = list(synthesis.cross_direction_needs or [])
    if not direction_needs and not cross_needs:
        return [], ["no_needs: 未产出任何读者需求，不生成实验建议"]

    all_metrics: List[ObservationMetric] = []
    experiments: List[CreationExperiment] = []

    # 内容类型索引（用于模拟指标的内容类型先验）
    content_types: Dict[str, str] = {}
    for s in run.single_note:
        st = getattr(s, "content_structure", None)
        if st is not None and getattr(st, "structure_valid", False):
            content_types[s.note_id] = st.content_type

    # 模拟模式的模拟后台行（一次生成，供所有实验复用）
    simulated_rows = None
    simulation = is_simulation_mode(mode)
    if simulation:
        from app.services.module_b_synthetic_backend import simulated_backend_rows
        from app.services.own_account_opencli import utc_now_iso

        simulated_rows = simulated_backend_rows(
            ds.works or [],
            read_at=now or utc_now_iso(),
            batch_id="stage3_sim_" + uuid.uuid4().hex[:8],
            content_types=content_types,
        )

    # --- 分作用域处理 ---
    for scope_level, needs, max_n in (
        ("direction", direction_needs, MAX_DIRECTION_EXPERIMENTS),
        ("account", cross_needs, MAX_ACCOUNT_EXPERIMENTS),
    ):
        if not needs:
            diagnostics.append(f"{scope_level}_needs_empty: 无{scope_level}级需求")
            continue

        clusters = _cluster_needs(needs)
        # 方向级：只保留 work_coverage >= 2 的簇（单篇孤立信号不生成独立实验）
        eligible: List[_NeedCluster] = []
        for c in clusters:
            if c.work_coverage < MIN_WORK_COVERAGE:
                diagnostics.append(
                    f"cluster_skipped_low_coverage: 「{c.representative.description[:40]}」"
                    f" 仅覆盖 {c.work_coverage} 篇作品，不生成独立实验"
                )
                continue
            if scope_level == "direction" and len(c.direction_ids) != 1:
                diagnostics.append(
                    f"cluster_skipped_scope: 方向级需求归属 {len(c.direction_ids)} 个方向，"
                    "不符合单一方向作用域"
                )
                continue
            eligible.append(c)

        if not eligible:
            diagnostics.append(f"{scope_level}_no_eligible: 无满足条件的{scope_level}级需求簇")
            continue

        # 优先级排序
        scored = sorted(
            eligible,
            key=lambda c: _priority(c)[0],
            reverse=True,
        )
        truncated = scored[max_n:]
        selected = scored[:max_n]
        for c in truncated:
            diagnostics.append(
                f"experiment_truncated: 「{c.representative.description[:40]}」"
                f" 优先级 {_priority(c)[0]} 未进入前 {max_n} 条（数量上限）"
            )

        # 作用域作品集合
        if scope_level == "direction":
            # 只取该方向的作品（方向归属由 Stage 2 的 ContentDirection 决定）
            scope_note_ids: Set[str] = set()
            dir_by_id = {
                d.direction_id: d
                for d in (run.account_synthesis.content_directions or [])
            }
            for c in selected:
                for did in c.direction_ids:
                    d = dir_by_id.get(did)
                    if d is not None:
                        scope_note_ids.update(d.note_ids or [])
        else:
            scope_note_ids = {w.note_id for w in (ds.works or [])}

        llm_map = (
            _llm_generate(
                selected,
                scope_note_ids=scope_note_ids,
                direction_hint=(
                    "方向级：每条实验只服务它所属的那一个内容方向，不得泛化到其它方向。"
                    if scope_level == "direction"
                    else "账号级：每条实验基于跨 ≥2 个内容方向的共同需求，"
                    "适用于整个账号，不要写成只服务某一个方向。"
                ),
                stat_window=CORPUS_WINDOW,
            )
            if use_llm
            else {}
        )

        for idx, cluster in enumerate(selected):
            rep = cluster.representative
            rejections: List[str] = []
            exp = _build_one_experiment(
                run=run,
                ds=ds,
                cluster=cluster,
                scope_level=scope_level,
                wording=llm_map.get(idx)
                or _fallback_wording(cluster, scope_level=scope_level),
                mode=mode,
                content_types=content_types,
                simulated_rows=simulated_rows,
                now=now,
                rejections=rejections,
            )
            if exp is None:
                for r in rejections:
                    diagnostics.append(f"experiment_rejected: {r}")
                if not rejections:
                    diagnostics.append(
                        f"experiment_rejected: 「{(rep.description or '')[:40]}」"
                        "证据核验未通过，未生成实验"
                    )
                continue
            experiments.append(exp)
            all_metrics.extend(exp.observation_metrics)

    if not experiments:
        diagnostics.append("no_experiments: 未产出任何符合条件的实验建议")

    return experiments, diagnostics


def _build_one_experiment(
    *,
    run: ModuleBAnalysisRun,
    ds: AccountPerformanceDataset,
    cluster: _NeedCluster,
    scope_level: str,
    wording: Dict[str, Any],
    mode: str,
    content_types: Dict[str, str],
    simulated_rows: Optional[Dict[str, List[Tuple[OwnWorkRecord, Any]]]],
    now: str,
    rejections: Optional[List[str]] = None,
) -> Optional[CreationExperiment]:
    """构造单条实验。证据/置信度/作用域全部程序判定。

    被拒收时把原因写入 `rejections`（供 diagnostics 使用）并返回 None。
    """
    rep = cluster.representative
    allowed = {w.note_id for w in (ds.works or [])}
    rejection_reasons: List[str] = rejections if rejections is not None else []

    # --- 证据核验 ---
    raw_supports: List[EvidenceRef] = []
    for n in cluster.needs:
        raw_supports.extend(n.supporting_evidence or [])
    supports, rejects = verify_evidence_list(
        raw_supports, works=ds.works or [], allowed_note_ids=allowed
    )
    # 只保留属于该簇来源需求的证据
    need_ids = {n.need_id for n in cluster.needs}
    supports = [
        e
        for e in supports
        if e.verified and e.note_id in (rep.supporting_note_ids or [])
    ]
    if not supports:
        return None

    raw_counters: List[EvidenceRef] = []
    for n in cluster.needs:
        raw_counters.extend(n.counter_evidence or [])
    counters, _ = verify_evidence_list(
        raw_counters, works=ds.works or [], allowed_note_ids=allowed
    )
    counters = [e for e in counters if e.verified][:_MAX_COUNTERS]
    # 结构隔离：SYNTHETIC 不得进入证据链
    supports = [e for e in supports if "SYNTHETIC" not in (e.source or "").upper()]
    counters = [e for e in counters if "SYNTHETIC" not in (e.source or "").upper()]
    if not supports:
        return None

    work_ids = sorted({e.note_id for e in supports})
    coverage = len(work_ids)

    # --- 作用域（程序判定） ---
    direction_ids = list(cluster.direction_ids)
    direction_names = list(cluster.direction_names)
    if scope_level == "direction":
        if len(direction_ids) != 1:
            return None
        direction_guard_detail = ""
    else:
        # 账号级：必须有**实际证据**横跨 ≥2 个内容方向。
        # 不采信 ReaderNeed.direction_ids / supporting_note_ids / LLM 自述。
        ok, guard_detail, covered_dirs = _cross_direction_evidence_ok(run, supports)
        direction_guard_detail = guard_detail
        if not ok:
            rejection_reasons.append(guard_detail)
            return None
        direction_ids = []
        direction_names = []

    # --- 指标计划 ---
    exp_placeholder = CreationExperiment(
        experiment_id="",
        scope_level=scope_level,  # type: ignore[arg-type]
        direction_ids=direction_ids,
        direction_names=direction_names,
        evidence_work_ids=work_ids,
    )
    metrics, metric_state, metric_reason = build_metric_plan(
        exp_placeholder,
        ds,
        run,
        mode=mode,
        needs=cluster.needs,
        simulated_rows=simulated_rows,
    )

    # --- 措辞校验（泛化措辞 / 口径违规） ---
    title = str(wording.get("title") or "").strip()
    hypothesis = str(wording.get("hypothesis") or "").strip()
    change_plan = str(wording.get("change_plan") or "").strip()
    pass_condition = str(wording.get("pass_condition") or "").strip()
    fail_condition = str(wording.get("fail_condition") or "").strip()

    for name, text in (
        ("title", title),
        ("hypothesis", hypothesis),
        ("change_plan", change_plan),
        ("pass_condition", pass_condition),
    ):
        bad = _contains_generic(text)
        if bad:
            return None

    # 口径纪律：只有当存在「有有效分母且统计周期一致」的比率指标时，
    # 才允许在判断条件里出现「率 / 转化率」这类表述；
    # 否则互动数量只能按数量表述，不得换算成率。
    has_valid_ratio = any(
        m.caliber.ratio
        and m.available
        and bool(m.caliber.denominator)
        and bool(m.caliber.numerator)
        and m.stat_window_aligned
        for m in metrics
    )
    if not has_valid_ratio:
        for name, text in (
            ("pass_condition", pass_condition),
            ("fail_condition", fail_condition),
        ):
            bad = _rate_violation(text)
            if bad:
                # 数量被描述成率 → 改写为数量口径表述
                if name == "pass_condition":
                    pass_condition = _strip_rate_words(pass_condition)
                else:
                    fail_condition = _strip_rate_words(fail_condition)

    if not title or not hypothesis or not change_plan or not pass_condition:
        # 字段不全 → 回退到程序化措辞
        fb = _fallback_wording(cluster, scope_level=scope_level)
        title = title or fb["title"]
        hypothesis = hypothesis or fb["hypothesis"]
        change_plan = change_plan or fb["change_plan"]
        pass_condition = pass_condition or fb["pass_condition"]
        fail_condition = fail_condition or fb["fail_condition"]

    confidence, confidence_reason = _confidence_for(
        work_coverage=coverage,
        is_cross_direction=(scope_level == "account"),
        counter_count=len(counters),
    )
    priority_score, priority_reason = _priority(cluster)

    if scope_level == "account" and direction_guard_detail:
        confidence_reason = f"{confidence_reason}；{direction_guard_detail}"

    synthetic_notice = ""
    if metric_state == "synthetic_simulation":
        synthetic_notice = SYNTHETIC_NOTICE

    limitations: List[str] = []
    if scope_level == "account" and direction_guard_detail:
        limitations.append(f"跨方向证据校验：{direction_guard_detail}")
    if coverage < 3:
        limitations.append(f"证据覆盖 {coverage} 篇作品，样本偏薄，结论不得升格为稳定规律。")
    if counters:
        limitations.append(f"存在 {len(counters)} 条反证，需在实验前确认反例是否已被覆盖。")
    if any(n.work_coverage == 1 for n in cluster.needs):
        limitations.append("含单篇孤立信号，仅作补充参考。")
    if metric_state in ("blocked_by_synthetic", "insufficient", "not_applicable"):
        limitations.append(
            "当前无可用的真实后台指标口径，本次实验仅能做内容向观察，不含表现对照。"
        )
    if metric_state == "synthetic_simulation":
        limitations.append("表现向基线为模拟数据，不构成任何真实经营结论。")

    exp = CreationExperiment(
        experiment_id="exp_" + uuid.uuid4().hex[:10],
        analysis_id=run.analysis_id,
        dataset_id=run.dataset_id,
        account_role=run.account_role,
        # Stage 4：记录来源账号，便于追溯 owner_account_key。
        # 仅作记录 —— 身份验证仍必须经 Experiment → AnalysisRun → Dataset 追溯。
        account_user_id=(ds.account_user_id or ""),
        title=title,
        scope_level=scope_level,  # type: ignore[arg-type]
        direction_ids=direction_ids,
        direction_names=direction_names,
        source_need_ids=[n.need_id for n in cluster.needs],
        source_need_descriptions=[n.description for n in cluster.needs],
        hypothesis=hypothesis,
        change_plan=change_plan,
        observation_metrics=metrics,
        pass_condition=pass_condition,
        fail_condition=fail_condition,
        supporting_evidence=supports[:_MAX_SUPPORTS],
        counter_evidence=counters,
        evidence_coverage=coverage,
        evidence_work_ids=work_ids,
        confidence=confidence,  # type: ignore[arg-type]
        confidence_reason=confidence_reason,
        priority_score=priority_score,
        priority_reason=priority_reason,
        metric_state=metric_state,  # type: ignore[arg-type]
        metric_state_reason=metric_reason,
        status="proposed",
        limitations=limitations,
        synthetic_notice=synthetic_notice,
        created_at=now,
        updated_at=now,
    )
    return exp


_RATE_REPLACEMENTS = (
    ("出现篇数/有评论作品数", "出现篇数与有评论作品数（分别记录，不相除）"),
    ("出现比例", "出现篇数"),
    ("该比例", "该类信号的出现篇数"),
    ("转化率", "涨粉数量"),
    ("互动率", "互动数量"),
    ("点击率", "点击数量"),
    ("阅读率", "阅读数量"),
    ("收藏率", "收藏数量"),
    ("评论率", "评论数量"),
    ("涨粉率", "涨粉数量"),
)


def _strip_rate_words(text: str) -> str:
    """把「率」表述降级为数量表述（口径纪律）。"""
    out = text or ""
    for src, dst in _RATE_REPLACEMENTS:
        out = out.replace(src, dst)
    # 兜底：把残留的「X率」改成「X数量」
    out = re.sub(r"([一-鿿]{1,4})率", r"\1数量", out)
    return out


__all__ = [
    "CLUSTER_JACCARD",
    "MAX_ACCOUNT_EXPERIMENTS",
    "MAX_DIRECTION_EXPERIMENTS",
    "MIN_WORK_COVERAGE",
    "build_experiments",
]
