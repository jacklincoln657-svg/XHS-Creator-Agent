"""受众共识的量化边界控制。

问题
----
审计发现：44 个真实快照里有 29 处群体程度判断（如「多数人认同」「评论区普遍认为」
「一致认可」）。抽查 3 例全部失真——把 3/10 条评论写成「普遍认同」，
把 7/10 写成「一致认可」。这类表述会以「共鸣点：」的前缀进入 Writer，
让 Writer 对受众需求形成错误判断。

产品要求
--------
「评论不能因为高赞、重复或多数认同而升级为事实。」

方案（两条路径，都可验证）
--------------------------
1. **不量化**：禁止使用「多数」「普遍」「一致」「大家都认为」等无依据的群体概括，
   改用可观察的说法（「有评论提出……」「部分评论提到……」）。
2. **需要量化**：必须给出支撑该判断的**评论来源下标**（`consensus_claims`），
   由**程序**校验下标合法性并计算条数与比例。LLM 不自报数量。

程序侧的确定性处理
------------------
- 群体量词出现在 `consensus` 里时，逐个判定：
  - 有 validated claim 支撑且比例达到该量词的阈值 → **保留**该量词，
    并在 claims 中记录经校验的条数（可核对）。
  - 否则 → **降级**为可观察的弱表述（多数→部分、普遍/一致→有些 等）。
- 降级只做"把强断言换成弱断言"，**不新增任何内容**，也不丢弃信息。

为什么不用「让 LLM 自报 N/M」
--------------------------
LLM 自报的数量无法验证——它可能数错、可能把一条当三条。来源下标是**可校验**的：
程序能确认下标确实落在传入的评论列表里，并据此算出真实条数。

与 Module B 的关系
-----------------
Module B 已有类似的逐条回原文校验，但服务的是**自有账号作品**（带真实 comment_id）。
本模块服务**第三方笔记评论区**（无真实 ID，只有位置下标），两者独立，
**不修改 Module B**。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

# ── 群体量词规则 ────────────────────────────────────────────────────────────
# (匹配模式, 需要的最低支撑比例, 降级后的弱表述)
# 阈值语义：
#   0.5  = 至少半数（"多数"）
#   0.8  = 接近全体（"普遍""一致""大家都"）
#   0.3  = 相当一部分（"许多人""很多人""多位""多人"）
#
# 注意："多数""部分""一些""有些""几位"属于**弱表述**，本身不构成群体夸大，
# 不在降级范围内。

_QUANTIFIER_RULES: Tuple[Tuple[re.Pattern, float, str], ...] = (
    # ── 接近全体：阈值 0.8 ───────────────────────────────────────────────
    # 规则按**具体 → 笼统**排序；先匹配到的先处理，避免评论区普遍吃掉
    # 评论普遍认为这类更具体的表达。
    (re.compile(r"评论区一致认可"), 0.8, "评论区部分评论认可"),
    (re.compile(r"评论区一致表达"), 0.8, "评论区部分评论表达"),
    (re.compile(r"评论区一致认为"), 0.8, "评论区部分评论认为"),
    (re.compile(r"评论区一致认同"), 0.8, "评论区部分评论认同"),
    (re.compile(r"评论区一致"), 0.8, "评论区部分评论"),
    (re.compile(r"一致认可"), 0.8, "部分评论认可"),
    (re.compile(r"一致表达"), 0.8, "部分评论表达"),
    (re.compile(r"一致认为"), 0.8, "部分评论认为"),
    (re.compile(r"一致认同"), 0.8, "部分评论认同"),
    (re.compile(r"一致"), 0.8, "有些评论"),
    (re.compile(r"所有人都认为"), 0.8, "一些评论认为"),
    (re.compile(r"所有人都"), 0.8, "一些评论"),
    (re.compile(r"所有人"), 0.8, "部分评论"),
    (re.compile(r"大家都认为"), 0.8, "一些评论认为"),
    (re.compile(r"大家都"), 0.8, "一些评论"),
    (re.compile(r"评论区普遍认为"), 0.8, "评论区部分评论认为"),
    (re.compile(r"评论区普遍认可"), 0.8, "评论区部分评论认可"),
    (re.compile(r"评论区普遍认同"), 0.8, "评论区部分评论认同"),
    (re.compile(r"评论区普遍觉得"), 0.8, "评论区部分评论觉得"),
    (re.compile(r"评论区普遍表达"), 0.8, "评论区部分评论表达"),
    (re.compile(r"评论区普遍"), 0.8, "评论区部分评论"),
    (re.compile(r"评论普遍认为"), 0.8, "部分评论认为"),
    (re.compile(r"评论普遍认可"), 0.8, "部分评论认可"),
    (re.compile(r"评论普遍认同"), 0.8, "部分评论认同"),
    (re.compile(r"评论普遍觉得"), 0.8, "部分评论觉得"),
    (re.compile(r"评论普遍"), 0.8, "部分评论"),
    (re.compile(r"普遍认为"), 0.8, "部分评论认为"),
    (re.compile(r"普遍认可"), 0.8, "部分评论认可"),
    (re.compile(r"普遍认同"), 0.8, "部分评论认同"),
    (re.compile(r"普遍觉得"), 0.8, "部分评论觉得"),
    (re.compile(r"普遍表达"), 0.8, "部分评论表达"),
    (re.compile(r"普遍以"), 0.8, "部分评论以"),
    (re.compile(r"普遍用"), 0.8, "部分评论用"),
    (re.compile(r"普遍"), 0.8, "有些评论"),
    # ── 至少半数：阈值 0.5 ───────────────────────────────────────────────
    (re.compile(r"绝大多数"), 0.5, "不少"),
    (re.compile(r"大多数"), 0.5, "一些"),
    (re.compile(r"大部分"), 0.5, "一些"),
    (re.compile(r"多数人认同"), 0.5, "部分评论认同"),
    (re.compile(r"多数人认为"), 0.5, "部分评论认为"),
    (re.compile(r"多数人误以为"), 0.5, "部分评论误以为"),
    (re.compile(r"多数人"), 0.5, "部分评论"),
    (re.compile(r"多数评论"), 0.5, "部分评论"),
    (re.compile(r"多数"), 0.5, "部分"),
    # ── 相当一部分：阈值 0.3 ─────────────────────────────────────────────
    (re.compile(r"许多人"), 0.3, "一些"),
    (re.compile(r"很多人"), 0.3, "一些"),
    (re.compile(r"不少人"), 0.3, "一些"),
    (re.compile(r"多位用户"), 0.3, "有用户"),
    (re.compile(r"多位"), 0.3, "有"),
    (re.compile(r"多人表达"), 0.3, "有评论表达"),
    (re.compile(r"多人"), 0.3, "有评论"),
)

# 强量词（会被降级或需要程序校验支撑）
STRONG_QUANTIFIERS = tuple(p.pattern for p, _, _ in _QUANTIFIER_RULES)

# 弱表述：本身不构成夸大，不降级
WEAK_QUANTIFIER_WORDS = ("部分", "一些", "有些", "几位", "个别", "少量")


@dataclass
class ConsensusClaim:
    """一条可验证的共识判断。

    `supported` 表示"**构成群体判断**"（至少 2 条不同评论支撑），
    不代表比例达标——比例是否达标由调用方按具体量词的阈值判断。
    """

    text: str
    source_indices: List[int] = field(default_factory=list)
    # 程序计算，不由 LLM 提供
    count: int = 0
    ratio: float = 0.0
    supported: bool = False

    def to_dict(self) -> Dict:
        return {
            "text": self.text,
            "source_indices": list(self.source_indices),
            "count": self.count,
            "ratio": round(self.ratio, 4),
            "supported": self.supported,
        }


def _char_overlap(a: str, b: str) -> float:
    """字符级 Jaccard 相似度（用于把 claim 与叙事句子对齐）。"""
    na = {c for c in (a or "") if not c.isspace()}
    nb = {c for c in (b or "") if not c.isspace()}
    if not na or not nb:
        return 0.0
    return len(na & nb) / len(na | nb)


def _split_clauses(text: str) -> List[str]:
    """按中文句读切分（保留量词所在的最小语义单元）。"""
    parts = re.split(r"[。！？；\n]+", text or "")
    return [p.strip() for p in parts if p and p.strip()]


def validate_claims(
    claims: Sequence,
    total_comments: int,
) -> List[ConsensusClaim]:
    """校验 LLM 给出的共识 claim，并计算真实条数与比例。

    - `source_indices` 必须是**合法下标**（0 ≤ i < total_comments）。
    - 越界下标直接剔除（不静默接受）。
    - 去重后统计条数 `count`，比例 `ratio = count / total_comments`。
    - `count < 2` 的不算群体判断（一条评论不能构成"群体"），
      标记 `supported=False`。
    """
    out: List[ConsensusClaim] = []
    total = max(0, int(total_comments))

    for raw in claims or []:
        if isinstance(raw, dict):
            text = str(raw.get("text") or "").strip()
            idx_raw = raw.get("source_indices") or []
        else:
            text = str(getattr(raw, "text", "") or "").strip()
            idx_raw = getattr(raw, "source_indices", None) or []
        if not text:
            continue

        valid: List[int] = []
        for i in idx_raw:
            try:
                n = int(i)
            except (TypeError, ValueError):
                continue
            if 0 <= n < total and n not in valid:
                valid.append(n)
        valid.sort()

        count = len(valid)
        ratio = (count / total) if total else 0.0
        out.append(
            ConsensusClaim(
                text=text,
                source_indices=valid,
                count=count,
                ratio=ratio,
                # `supported` 只表示"**构成群体判断**"（至少 2 条不同评论支撑）。
                # 比例是否达标由调用方按**具体量词的门槛**判断（多数 0.5 / 普遍 0.8），
                # 不在这里写死。
                supported=(count >= 2),
            )
        )
    return out


def _clause_is_backed(clause: str, claims: Sequence[ConsensusClaim]) -> bool:
    """判断某个含量词的句子是否有**可验证**的 claim 支撑。

    支撑条件：存在一个 supported 的 claim，其文本与该句有足够字符重合
    （≥0.45），或该 claim 文本本身就是该句的子串。
    """
    for c in claims:
        if not c.supported:
            continue
        if c.text and c.text in clause:
            return True
        if _char_overlap(c.text, clause) >= 0.45:
            return True
    return False


def _best_ratio_for_clause(
    clause: str, claims: Sequence[ConsensusClaim]
) -> float:
    """该句相关的 claim 里最高的支撑比例。

    只看与该句有实质关联的 claim（子串或字符重合 ≥0.45）。
    """
    best = 0.0
    for c in claims:
        if not c.supported:
            continue
        related = (c.text and c.text in clause) or _char_overlap(c.text, clause) >= 0.45
        if related:
            best = max(best, c.ratio)
    return best


def apply_quantifier_guard(
    text: str,
    claims: Sequence[ConsensusClaim],
) -> Tuple[str, List[Dict]]:
    """对含群体量词的文本执行确定性降级。

    返回 (处理后的文本, 违规记录列表)。
    违规记录用于审计，不参与创作。

    处理规则：
    - 含强量词的句子若有可验证 claim 支撑、且**实际比例达标** → **保留**原量词。
      （量词是"多数"还是"普遍"，各自有不同的比例门槛，程序按门槛核对。）
    - 否则 → 把强量词降级为弱表述（只换词，不加内容、不删信息）。
    """
    if not text:
        return text, []

    violations: List[Dict] = []
    clauses = _split_clauses(text)
    out_clauses: List[str] = []

    for clause in clauses:
        # 一句话里可能含**多个**量词（如"评论区普遍认为…，多数人认同…"）。
        # 逐个量词判定，而不是只看第一个。
        hits: List[Tuple[re.Pattern, float, str]] = []
        taken: List[Tuple[int, int]] = []
        for pat, threshold, weak in _QUANTIFIER_RULES:
            for m in pat.finditer(clause):
                s, e = m.span()
                if any(not (e <= ts or s >= te) for ts, te in taken):
                    continue  # 与已匹配量词重叠
                taken.append((s, e))
                hits.append((pat, threshold, weak))
        if not hits:
            out_clauses.append(clause)
            continue

        best_ratio = _best_ratio_for_clause(clause, claims)
        new_clause = clause
        for pat, threshold, weak in hits:
            if best_ratio >= threshold:
                continue  # 比例达标 → 保留该量词
            new_clause = pat.sub(weak, new_clause)
            violations.append(
                {
                    "clause": clause,
                    "quantifier": pat.pattern,
                    "downgraded_to": new_clause,
                    "required_ratio": threshold,
                    "best_supported_ratio": round(best_ratio, 4),
                    "reason": "unsupported_group_claim",
                }
            )
        out_clauses.append(new_clause)

    return "；".join(out_clauses), violations


def render_verified_claims(
    claims: Sequence[ConsensusClaim],
    total_comments: int,
    *,
    limit: int = 3,
) -> List[str]:
    """把经校验的 claim 渲染成可核对的表述（带真实条数）。"""
    out: List[str] = []
    for c in claims:
        if not c.supported:
            continue
        out.append(f"「{c.text}」有 {c.count}/{total_comments} 条评论提到")
        if len(out) >= limit:
            break
    return out


__all__ = [
    "ConsensusClaim",
    "STRONG_QUANTIFIERS",
    "WEAK_QUANTIFIER_WORDS",
    "apply_quantifier_guard",
    "render_verified_claims",
    "validate_claims",
]
