"""DeepRank：正文 / 互动计数 / 证据完整度打分筛选。

⚠️ 阶段五 A3（三入口筛选统一）后：**旧评分逻辑已退役，禁止再接入。**
------------------------------------------------
本模块原由三个采集入口共同使用（`_crawl_hybrid` / `_crawl_opencli` /
`_crawl_playwright`）。阶段五 A3 后：

- 三个入口的筛选机制**统一为 v7 单维相关性**（LLM 基于 ResearchBrief 判断
  方向贴合度 + Python 互动排序），见 `hybrid_material_selector`；
- **DeepRank 评分逻辑已从生产代码全部摘除** —— `deeprank_select` /
  `deeprank_score` / `reject_reason` / `collect_matched_terms` 在
  `app/` 与 `scripts/` 下**零生产调用**，三个入口均不再使用。

**新代码不得再调用本模块的评分函数。** 需要的筛选能力请用 v7 筛选模块
（`app/services/research/` 下的 v7 gate 与 hybrid 适配层）。

**保留**（仍有真实生产消费方，不可删）：

- `expand_anchor_terms` / `brief_relevance_signals` —— 供 PreRank 标题加分
  使用 Brief 锚点（`XHSCrawler._prerank_topic_words`）；
- `evidence_level` —— 三入口共用的证据完整度分级（none / preliminary / sufficient）。

**保留但已无生产调用方**（仅供历史回归测试直接引用 —— 7 个测试文件 import
这些符号，删除会扩大到约 150 处历史测试修改，不属于 A3 必要范围；
按「不得仅因文件行数多就整体删除」的约定保留，逻辑保持原样）：

- `deeprank_select` / `deeprank_score` / `reject_reason` /
  `collect_matched_terms` —— 原评分与准入实现；
- `INVALID_AD_WORDS` / `ANCHOR_MISS_SOFT_PASS_MIN_CHARS` /
  `GENERIC_TASK_TERMS` / `CIRCLE_ONLY_TERMS` / `FORM_ONLY_CUES` /
  `TASK_FORM_CUES` —— 四张既有词表（逐元素有历史回归断言）。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, List, Optional, Sequence, Tuple

from app.models.schemas import NoteItem, ResearchBrief

INVALID_AD_WORDS = ["商单", "广告", "投放合作", "品牌合作"]

# 锚点未命中时的软通过：正文须足够长且命中 Brief relevance_terms。
# 用于 aliases 过窄（如「职场新人」整串）漏掉语义相关长文；短段子/标签帖仍拒。
# 阈值取自 workplace 审计：误拒长文 ~1000 字，合理拒绝段子 ~180 字。
ANCHOR_MISS_SOFT_PASS_MIN_CHARS = 280

# 任务词不能单独充当领域证据（长文娱乐帖会因此软通过）。
GENERIC_TASK_TERMS = frozenset(
    {
        "发行",
        "专辑",
        "新专辑",
        "新专",
        "新发行",
        "新曲",
        "ep",
        "歌单",
        "歌单分享",
        "音乐推荐",
        "专辑封面",
    }
)
# 圈层标签：命中不能证明「术曲推荐 / 本次新发行」材料。
CIRCLE_ONLY_TERMS = frozenset({"术力口"})
# 组织体裁词：可参考，但不能当作任务证据，也不能单独放行。
FORM_ONLY_CUES = frozenset({"清单", "汇总", "名单", "周更", "栏目"})
# 与「本周新发行」同类的任务向形式词；须另有推荐领域证据。
TASK_FORM_CUES = frozenset({"新发行", "新专辑", "新专", "专辑推荐", "发行整理"})


def _is_generic_task_term(term: str) -> bool:
    """是否为「任务泛词」（不能单独充当领域证据）。"""
    t = str(term or "").strip()
    if not t:
        return True
    return t in GENERIC_TASK_TERMS


def _is_circle_only_term(term: str) -> bool:
    """是否为「圈层标签」（命中不能证明材料有效）。"""
    t = str(term or "").strip()
    if not t:
        return True
    return t in CIRCLE_ONLY_TERMS


def _nongeneric_relevance_terms(relevance_terms: Optional[List[str]]) -> List[str]:
    """剔除泛词与圈层标签后的 relevance_terms（软通过用的「领域依据」）。"""
    out: List[str] = []
    for w in relevance_terms or []:
        s = str(w or "").strip()
        if not s:
            continue
        if _is_generic_task_term(s) or _is_circle_only_term(s):
            continue
        out.append(s)
    return out


def _recommendation_domain_terms(retrieval_policy: object | None) -> List[str]:
    """参考定位：术曲推荐相关扩词。去掉任务泛词和圈层标签。"""
    if retrieval_policy is None:
        return []
    out: List[str] = []
    seen = set()
    for raw in list(getattr(retrieval_policy, "query_expansions", None) or [])[:16]:
        t = str(raw or "").strip()
        if not t or t in seen:
            continue
        if _is_generic_task_term(t) or _is_circle_only_term(t):
            continue
        if t in FORM_ONLY_CUES:
            continue
        seen.add(t)
        out.append(t)
    return out


def _task_evidence_terms(
    relevance_terms: Optional[List[str]],
    form_cues: Optional[List[str]] = None,
) -> List[str]:
    """任务证据词：relevance_terms 中的泛词/任务向形式词 + form_cues 中的任务形式词。

    这些词**只能**与「推荐领域证据」同时命中才成立（辅通道），不能单独充当领域证据。

    **排除 `FORM_ONLY_CUES`**（清单 / 汇总 / 名单 / 周更 / 栏目）：
    组织体裁词「可参考，但不能当作任务证据，也不能单独放行」——
    若纳入，「汇总：术曲个人喜好表」这类纯汇总帖会借「汇总」拿到任务证据而误放行。
    """
    out: List[str] = []
    seen = set()

    def _add(term: str) -> None:
        s = str(term or "").strip()
        if not s or s in seen:
            return
        seen.add(s)
        out.append(s)

    for w in relevance_terms or []:
        s = str(w or "").strip()
        if not s:
            continue
        if _is_generic_task_term(s) or s in TASK_FORM_CUES:
            _add(s)
    for c in form_cues or []:
        s = str(c or "").strip()
        if not s:
            continue
        # 只收任务向形式词；组织体裁词（FORM_ONLY_CUES）不作任务证据
        if s in TASK_FORM_CUES:
            _add(s)
    return out


def _within_one_year(publish_time: Optional[str]) -> bool:
    if not publish_time:
        return True
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            dt = datetime.strptime(publish_time.strip(), fmt)
            return dt >= datetime.now() - timedelta(days=365)
        except ValueError:
            continue
    return True


def _norm(s: str) -> str:
    return (s or "").casefold()


def _contains(haystack: str, needle: str) -> bool:
    n = (needle or "").strip()
    if not n:
        return False
    return _norm(n) in _norm(haystack)


def expand_anchor_terms(aliases: Sequence[str]) -> List[str]:
    """从 aliases 展开主题锚点（整串 + 分词片段，长度>=2）。"""
    out: List[str] = []
    seen = set()
    for raw in aliases or []:
        a = (raw or "").strip()
        if not a:
            continue
        parts = [a] + [p for p in re.split(r"[\s/|,，、]+", a) if p]
        for p in parts:
            p = p.strip()
            if len(p) < 2:
                continue
            key = _norm(p)
            if key in seen:
                continue
            seen.add(key)
            out.append(p)
    return out


def brief_relevance_signals(brief: Any) -> dict:
    """从 ResearchBrief / dict 提取 Brief 主题信号。

    阶段五 A3 后：只有 PreRank 的标题加分消费 `anchors`；
    `relevance_terms` / `exclude_terms` 保留字段以兼容既有调用方与历史测试。
    """
    if brief is None:
        return {"anchors": [], "relevance_terms": [], "exclude_terms": []}
    if isinstance(brief, ResearchBrief):
        aliases = list(brief.aliases or [])
        rel = list(brief.relevance_terms or [])
        excl = list(brief.exclude_terms or [])
    elif isinstance(brief, dict):
        aliases = list(brief.get("aliases") or [])
        rel = list(brief.get("relevance_terms") or [])
        excl = list(brief.get("exclude_terms") or [])
    else:
        aliases = list(getattr(brief, "aliases", None) or [])
        rel = list(getattr(brief, "relevance_terms", None) or [])
        excl = list(getattr(brief, "exclude_terms", None) or [])
    return {
        "anchors": expand_anchor_terms([str(x) for x in aliases]),
        "relevance_terms": [str(x).strip() for x in rel if str(x).strip()],
        "exclude_terms": [str(x).strip() for x in excl if str(x).strip()],
    }


def reject_reason(
    note: NoteItem,
    *,
    topic_words: Optional[List[str]] = None,
    min_comments: int = 0,
    min_likes: int = 0,
    min_favorites: int = 0,
    relevance_terms: Optional[List[str]] = None,
    exclude_terms: Optional[List[str]] = None,
    anchor_terms: Optional[List[str]] = None,
    form_cues: Optional[List[str]] = None,
    retrieval_policy: Optional[object] = None,
) -> Optional[str]:
    """
    正文门槛（非「仅凭 keyword_used」）：
    - exclude_terms：Brief 硬排除，命中即拒。
    - topic_words：显式话题硬匹配（兼容旧行为）。
    - 否则若有 anchor_terms（aliases 展开）：至少命中一个锚点；
      未命中时：长文 + 非泛化、非圈层 relevance 可软通过（职场 intern）；
      有参考卡时，推荐领域证据且同时有任务证据可辅通道通过。
      「发行」不能证明领域；「汇总/清单」和「术力口」圈层标签不能单独或两两放行。
    - 否则若有 relevance_terms：至少命中一个（补 topic_words 为空的漏洞；
      含泛词时按领域依据判定，纯泛词命中需正文足够长且软通过）。
    - 互动量 / 时间：显式门槛；超一年内容拒绝。
    """
    topic_words = [w for w in (topic_words or []) if (w or "").strip()]
    relevance_terms = [w for w in (relevance_terms or []) if (w or "").strip()]
    exclude_terms = [w for w in (exclude_terms or []) if (w or "").strip()]
    anchor_terms = [w for w in (anchor_terms or []) if (w or "").strip()]

    if not (note.content or note.title):
        return "无正文"
    text = f"{note.title or ''} {note.content or ''}"
    body = (note.content or "").strip()
    if any(w in text for w in INVALID_AD_WORDS):
        return "广告词"
    for ex in exclude_terms:
        if _contains(text, ex):
            return f"排除词:{ex}"
    if topic_words:
        if not any(_contains(text, w) for w in topic_words):
            return "话题词不匹配"
    elif anchor_terms:
        if not any(_contains(text, a) for a in anchor_terms):
            domain_rel = _nongeneric_relevance_terms(relevance_terms)
            # 兜底：当泛词把领域依据剔光（domain_rel 为空）时，
            # 退回到**未经泛词剔除**的 relevance_terms 做软通过判断。
            soft_rel = domain_rel or [w for w in relevance_terms if (w or "").strip()]
            soft_ok = (
                bool(soft_rel)
                and len(body) >= ANCHOR_MISS_SOFT_PASS_MIN_CHARS
                and any(_contains(body, w) for w in soft_rel)
            )
            rec_domain = _recommendation_domain_terms(retrieval_policy)
            task_terms = _task_evidence_terms(relevance_terms, form_cues)
            rec_ok = any(_contains(text, t) for t in rec_domain)
            task_ok = any(_contains(text, t) for t in task_terms)
            aux_ok = retrieval_policy is not None and rec_ok and task_ok
            if not soft_ok and not aux_ok:
                return "缺少主题锚点"
    elif relevance_terms:
        if not any(_contains(text, w) for w in relevance_terms):
            return "相关词不匹配"
    if note.comments < min_comments:
        return f"评论{note.comments}<{min_comments}"
    if note.likes < min_likes:
        return f"点赞{note.likes}<{min_likes}"
    if note.favorites < min_favorites:
        return f"收藏{note.favorites}<{min_favorites}"
    if note.publish_time and not _within_one_year(note.publish_time):
        return f"超一年({note.publish_time})"
    return None


def _note_obs_id(note: NoteItem) -> str:
    """O2 note_id：仅当 URL 可抽出稳定 id 时填写；否则空串（不用 hash 兜底伪造）。"""
    url = (note.url or "").strip()
    if not url:
        return ""
    try:
        from app.services.note_bundle_store import extract_note_id

        return extract_note_id(url, fallback="") or ""
    except Exception:
        return ""


def collect_matched_terms(text: str, terms: Optional[List[str]]) -> List[str]:
    """与 deeprank_score / reject_reason 相同的 `_contains` 词面命中列表（仅观测）。"""
    out: List[str] = []
    for term in terms or []:
        if _contains(text, term) and term not in out:
            out.append(term)
    return out


def deeprank_score(
    note: NoteItem,
    *,
    anchor_terms: Optional[List[str]] = None,
    relevance_terms: Optional[List[str]] = None,
    retrieval_policy: Optional[object] = None,
) -> float:
    """样本内相对用的绝对分：互动 + 正文完整度 + 主题命中加分。非爆款标签。"""
    engagement = note.likes * 0.4 + note.favorites * 0.4 + note.comments * 0.2
    body_bonus = 0.0
    if note.content and note.content != note.title:
        body_bonus += 15.0
    if note.tags:
        body_bonus += min(10.0, 2.0 * len(note.tags))
    if note.publish_time:
        body_bonus += 5.0

    text = f"{note.title or ''} {note.content or ''}"
    topic_bonus = 0.0
    for a in anchor_terms or []:
        if _contains(text, a):
            topic_bonus += 25.0
    for w in relevance_terms or []:
        if _contains(text, w):
            topic_bonus += 8.0
    topic_bonus = min(topic_bonus, 80.0)
    policy_delta = 0.0
    if retrieval_policy is not None:
        from app.services.retrieval_policy import deeprank_policy_delta

        policy_delta = deeprank_policy_delta(
            note.title or "", note.content or "", retrieval_policy  # type: ignore[arg-type]
        )
    return engagement + body_bonus + topic_bonus + policy_delta


def deeprank_select(
    notes: List[NoteItem],
    *,
    topic_words: Optional[List[str]] = None,
    min_comments: int = 0,
    min_likes: int = 0,
    min_favorites: int = 0,
    target_count: int = 20,
    relevance_terms: Optional[List[str]] = None,
    exclude_terms: Optional[List[str]] = None,
    anchor_terms: Optional[List[str]] = None,
    retrieval_policy: Optional[object] = None,
    form_cues: Optional[List[str]] = None,
    return_meta: bool = False,
):
    """筛选并截断至 target_count。

    return_meta=True 时额外返回观测字典（不改变 accept/reject 决策）：
      {
        "rejects": [{reason, title, url, note_id}, ...],  # 完整，含过滤拒绝
        "accepted": [{note_id, url, score, matched_anchors, matched_task_terms}, ...],
      }
    matched_* 来自与打分相同的 `_contains` 词面命中；matched_task_terms = relevance_terms 命中。
    """
    from app.services.retrieval_policy import form_cues_for

    cues = list(form_cues or [])
    if not cues and retrieval_policy is not None:
        cues = form_cues_for(None, retrieval_policy)

    accepted: List[Tuple[float, NoteItem]] = []
    rejects: List[str] = []
    rejects_full: List[dict] = []
    for note in notes:
        reason = reject_reason(
            note,
            topic_words=topic_words,
            min_comments=min_comments,
            min_likes=min_likes,
            min_favorites=min_favorites,
            relevance_terms=relevance_terms,
            exclude_terms=exclude_terms,
            anchor_terms=anchor_terms,
            form_cues=cues,
            retrieval_policy=retrieval_policy,
        )
        if reason:
            preview = (note.title or note.url or "")[:40]
            rejects.append(f"{reason}:{preview}")
            rejects_full.append(
                {
                    "reason": reason,
                    "title": (note.title or "")[:80],
                    "url": note.url or "",
                    "note_id": _note_obs_id(note),
                }
            )
            continue
        accepted.append(
            (
                deeprank_score(
                    note,
                    anchor_terms=anchor_terms,
                    relevance_terms=relevance_terms,
                    retrieval_policy=None,
                ),
                note,
            )
        )
    if retrieval_policy is not None and accepted:
        from app.services.retrieval_policy import (
            combine_deeprank_with_policy,
            deeprank_policy_delta,
        )

        max_base = max(s for s, _ in accepted)
        combined: List[Tuple[float, NoteItem]] = []
        for base, note in accepted:
            pd = deeprank_policy_delta(note.title or "", note.content or "", retrieval_policy)
            combined.append((combine_deeprank_with_policy(base, pd, max_base), note))
        accepted = combined
    accepted.sort(key=lambda x: x[0], reverse=True)
    selected = accepted[:target_count]
    notes_out = [n for _, n in selected]
    if not return_meta:
        return notes_out, rejects

    accept_rows: List[dict] = []
    for score, note in selected:
        text = f"{note.title or ''} {note.content or ''}"
        accept_rows.append(
            {
                "note_id": _note_obs_id(note),
                "url": note.url or "",
                "score": float(score),
                # 与 deeprank_score 中锚点 / relevance_terms 的 `_contains` 循环一致
                "matched_anchors": collect_matched_terms(text, anchor_terms),
                "matched_task_terms": collect_matched_terms(text, relevance_terms),
            }
        )
    return notes_out, rejects, {
        "rejects": rejects_full,
        "accepted": accept_rows,
    }


def evidence_level(accepted_count: int, deep_fetched: int) -> str:
    """证据完整度分级：none / preliminary / sufficient（三入口共用）。"""
    if accepted_count <= 0:
        return "none"
    if accepted_count < 3 or (deep_fetched > 0 and accepted_count / deep_fetched < 0.25):
        return "preliminary"
    return "sufficient"
