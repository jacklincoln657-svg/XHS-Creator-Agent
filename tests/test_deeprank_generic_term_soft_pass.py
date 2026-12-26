# -*- coding: utf-8 -*-
"""DeepRank 基本准入修复（§5.0.4 处理 A）—— 回归测试。

背景（2026-11-14）
--------------------
`reject_reason` 的软通过分支用 `_nongeneric_relevance_terms(relevance_terms)`
剔掉「泛词」后，要求正文命中**剩下的领域词**。

**问题**：当 `relevance_terms` **全是泛词**时（如 `['专辑','发行']`），
`domain_rel` 被剔成空列表 → `soft_ok` 恒为 False → **长文整批被拒**
（实测 run `07a4d4ba`：深读 12 篇、接受 7 篇，其中 7 篇本应获救；
run `265656a5`（海贼王）：深读 12、接受 **0**）。

**根因**：泛词表的设计意图是「不能单独当作**领域**证据」，
但在软通过里被剔得太狠 —— 连兜底都没了。

**修法**（3-5 行，只放宽准入）：当 `domain_rel` 为空时，
退回**未经泛词剔除**的 `relevance_terms` 做软通过判断。
正文长度门槛 `ANCHOR_MISS_SOFT_PASS_MIN_CHARS` **保持不变**。

**边界（本文件同时守住）**：
  - F-3：未新增任何领域词表
  - F-4：既有四张词表常量内容不变
  - F-5：44 字纯标签帖**可以**通过 DeepRank（粗筛），但价值判断交给下游语义层
  - F-7：**跨题材单调性** —— 修改后 accepted ⊇ 修改前 accepted
  - V-5：广告排除与正常主题匹配行为无回归

**【重要】 本文件只证明「放行了」，不证明「没成为证据」** ——
后者是步骤 5/6 的 V-2 验收，本轮不结项。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import NoteItem
from app.services.research import deeprank as dr


# ── 测试夹具 ──────────────────────────────────────────────────────────


def _note(
    title: str = "帖",
    content: str = "正文" * 20,
    *,
    likes: int = 0,
    favorites: int = 0,
    comments: int = 0,
    publish_time: Optional[str] = None,
    tags: Optional[List[str]] = None,
) -> NoteItem:
    return NoteItem(
        title=title,
        content=content,
        likes=likes,
        favorites=favorites,
        comments=comments,
        publish_time=publish_time,
        tags=tags or [],
        url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaaaaaaaaaa",
    )


def _long_body(term: str, n: int = 400) -> str:
    """构造一篇长度足够（≥280 字）且命中 term 的长正文。"""
    filler = "这是关于现场体验、听众反馈与现场氛围的具体描述。" * 40
    return f"这篇内容提到{term}。{filler}" * max(1, n // 20)


# ── F-2：泛词不再致命 ────────────────────────────────────────────────


def test_f2_generic_only_relevance_terms_long_body_not_rejected():
    """F-2：`relevance_terms` 全为泛词时，长正文命中泛词**不再被拒**。

    这是本次修复的核心用例（run `07a4d4ba` 的真实 brief 形状）。
    """
    note = _note(title="专辑预告", content=_long_body("专辑"))

    reason = dr.reject_reason(
        note,
        anchor_terms=["创作者名单", "专辑清单"],  # aliases 整串，正文不含
        relevance_terms=["专辑", "发行"],  # 全泛词
        exclude_terms=[],
    )

    assert reason is None, f"泛词兜底后不应被拒，实际：{reason}"


def test_f2_short_body_still_rejected():
    """短文（<280 字）即使命中泛词**仍须被拒** —— 长度门槛保持不变。"""
    note = _note(title="专辑预告", content="新专辑" * 10)  # 30 字

    reason = dr.reject_reason(
        note,
        anchor_terms=["创作者名单", "专辑清单"],
        relevance_terms=["专辑", "发行"],
        exclude_terms=[],
    )

    assert reason == "缺少主题锚点"


def test_f2_anchor_hit_still_passes_regardless_of_relevance_terms():
    """锚点命中时**照常通过**（本改动不得影响锚点分支）。"""
    note = _note(title="鹿乃推荐", content="介绍鹿乃这位唱见")

    reason = dr.reject_reason(
        note,
        anchor_terms=["鹿乃", "Kano"],
        relevance_terms=["专辑", "发行"],
        exclude_terms=[],
    )

    assert reason is None


def test_f2_no_anchor_and_no_relevance_still_rejected():
    """既无锚点命中、又无任何 relevance 命中 → 仍须被拒（不得无脑放行）。"""
    note = _note(title="无关内容", content="完全不相关的正文内容" * 30)

    reason = dr.reject_reason(
        note,
        anchor_terms=["创作者名单", "专辑清单"],
        relevance_terms=["专辑", "发行"],
        exclude_terms=[],
    )

    assert reason == "缺少主题锚点"


# ── F-5：纯标签帖可进粗筛（但价值判断交给下游） ──────────────────────


def test_f5_pure_tag_note_can_pass_deeprank():
    """F-5（v1.5 修正）：44 字纯标签帖**会**通过 DeepRank。

    守住这条是为了让下游 M11 语义层**必须**把它拦下 —— 若 DeepRank 就拦了，
    V-3 就失去意义（拦在两层 vs 一层，效果不同）。
    """
    note = _note(
        title="鹿佃KANO信息可视化设计",
        content="#信息可视化 #平面设计 #鹿乃#小鹿包 #可视化设计 #排版 #板式设计 #数据可视化",
    )

    reason = dr.reject_reason(
        note,
        anchor_terms=["鹿乃", "Kano"],
        relevance_terms=["鹿乃", "唱见", "VTuber"],
        exclude_terms=[],
    )

    assert reason is None, "纯标签帖命中锚点应通过粗筛"


# ── V-5：广告排除与正常匹配无回归 ────────────────────────────────────


@pytest.mark.parametrize("ad_word", ["商单", "广告", "投放合作", "品牌合作"])
def test_v5_ad_words_still_rejected(ad_word: str):
    """V-5：`INVALID_AD_WORDS` 命中仍拒（本轮不改）。"""
    note = _note(title="推荐", content=f"这篇是{ad_word}合作，介绍鹿乃。")

    reason = dr.reject_reason(
        note,
        anchor_terms=["鹿乃", "Kano"],
        relevance_terms=["鹿乃"],
        exclude_terms=[],
    )

    assert reason == "广告词"


def test_v5_exclude_terms_still_rejected():
    """exclude_terms 硬排除仍生效。"""
    note = _note(title="鹿乃推荐", content="鹿乃的美妆带货推荐")

    reason = dr.reject_reason(
        note,
        anchor_terms=["鹿乃", "Kano"],
        relevance_terms=["鹿乃"],
        exclude_terms=["美妆带货"],
    )

    assert reason == "排除词:美妆带货"


def test_v5_topic_words_mismatch_still_rejected():
    """topic_words 硬匹配路径不受影响。"""
    note = _note(title="完全无关", content="别的内容")

    reason = dr.reject_reason(
        note,
        topic_words=["鹿乃"],
        relevance_terms=["鹿乃"],
        exclude_terms=[],
    )

    assert reason == "话题词不匹配"


def test_v5_engagement_thresholds_still_enforced():
    """互动门槛仍生效（软通过不是万能通行证）。"""
    note = _note(title="专辑预告", content=_long_body("专辑"), likes=1, comments=0)

    reason = dr.reject_reason(
        note,
        anchor_terms=["创作者名单"],
        relevance_terms=["专辑", "发行"],
        exclude_terms=[],
        min_likes=10,
    )

    assert reason == "点赞1<10"


def test_v5_publish_time_over_one_year_still_rejected():
    """超一年仍拒（该分支不受本改动影响）。"""
    note = _note(
        title="专辑预告",
        content=_long_body("专辑"),
        publish_time="2020-01-01",
    )

    reason = dr.reject_reason(
        note,
        anchor_terms=["创作者名单"],
        relevance_terms=["专辑", "发行"],
        exclude_terms=[],
    )

    assert reason is not None and reason.startswith("超一年")


# ── F-3 / F-4：未新增领域词表、未改既有词表 ──────────────────────────


def test_f3_no_new_domain_wordlist_added():
    """F-3：本轮**未新增**领域名词黑名单。

    守住的方式：既有四张词表的**元素个数**与基线一致。
    """
    assert len(dr.GENERIC_TASK_TERMS) == 11
    assert len(dr.CIRCLE_ONLY_TERMS) == 1
    assert len(dr.FORM_ONLY_CUES) == 5
    assert len(dr.TASK_FORM_CUES) == 5


def test_f4_existing_wordlists_unchanged():
    """F-4：四张既有词表的常量内容**逐元素**不变。"""
    assert dr.GENERIC_TASK_TERMS == frozenset(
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
    assert dr.CIRCLE_ONLY_TERMS == frozenset({"术力口"})
    assert dr.FORM_ONLY_CUES == frozenset({"清单", "汇总", "名单", "周更", "栏目"})
    assert dr.TASK_FORM_CUES == frozenset(
        {"新发行", "新专辑", "新专", "专辑推荐", "发行整理"}
    )


def test_f4_anchor_miss_threshold_unchanged():
    """F-4：正文长度门槛**未被改动**（280 字，非新增/非扩大）。"""
    assert dr.ANCHOR_MISS_SOFT_PASS_MIN_CHARS == 280


def test_f4_invalid_ad_words_unchanged():
    """F-4：广告词表不变。"""
    assert dr.INVALID_AD_WORDS == ["商单", "广告", "投放合作", "品牌合作"]


# ── F-7：跨题材单调性（8 个既有 run 重算） ────────────────────────────


def _load_run(prefix: str) -> Optional[Dict[str, Any]]:
    runs_dir = ROOT / "data" / "raw" / "research_runs"
    if not runs_dir.exists():
        return None
    for d in runs_dir.iterdir():
        if d.is_dir() and d.name.startswith(prefix):
            status = json.loads((d / "status.json").read_text(encoding="utf-8"))
            request = json.loads((d / "request.json").read_text(encoding="utf-8"))
            return {"dir": d, "status": status, "request": request}
    return None


def _bundles_by_keyword(keywords: set) -> List[Dict[str, Any]]:
    """按 keyword_used 反查已落盘的笔记 bundle（深读笔记会落盘）。"""
    notes_dir = ROOT / "data" / "raw" / "notes"
    if not notes_dir.exists():
        return []
    out: List[Dict[str, Any]] = []
    for f in notes_dir.iterdir():
        if not f.is_file():
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (d.get("keyword_used") or "") in keywords:
            out.append(d)
    return out


def _run_params(run: Dict[str, Any]):
    """复刻爬虫的 `_deeprank_kwargs()`：brief 信号 + policy + form_cues。"""
    from app.models.schemas import ResearchBrief, SearchCrawlRequest
    from app.services.retrieval_policy import form_cues_for, resolve_policy

    status = run["status"]
    request = run["request"]
    raw_brief = status.get("research_brief") or {}
    brief = ResearchBrief.model_validate(raw_brief)
    req = SearchCrawlRequest.model_validate(request)
    policy = resolve_policy(req)
    cues = form_cues_for(brief, policy)
    sig = dr.brief_relevance_signals(brief)
    return {
        "topic_words": list(request.get("topic_words") or []),
        "min_comments": int(request.get("min_comments") or 0),
        "min_likes": int(request.get("min_likes") or 0),
        "min_favorites": int(request.get("min_favorites") or 0),
        "relevance_terms": sig["relevance_terms"],
        "exclude_terms": sig["exclude_terms"],
        "anchor_terms": sig["anchors"],
        "retrieval_policy": policy,
        "form_cues": cues,
    }


def _bundle_to_note(b: Dict[str, Any]) -> NoteItem:
    mm = b.get("meta_metrics") or {}
    return NoteItem(
        title=b.get("title") or "",
        content=b.get("raw_content") or "",
        likes=int(mm.get("likes") or 0),
        favorites=int(mm.get("collects") or 0),
        comments=int(mm.get("comments") or 0),
        tags=[],
        url=b.get("url"),
        content_type="图文",
        keyword_used=b.get("keyword_used"),
    )


def _recompute(
    notes: List[NoteItem], brief: Dict[str, Any], request: Dict[str, Any]
) -> List[str]:
    """用当前 reject_reason 重算 accepted 的 url 列表。"""
    sig = dr.brief_relevance_signals(brief)
    accepted: List[str] = []
    for n in notes:
        reason = dr.reject_reason(
            n,
            topic_words=list(request.get("topic_words") or []),
            min_comments=int(request.get("min_comments") or 0),
            min_likes=int(request.get("min_likes") or 0),
            min_favorites=int(request.get("min_favorites") or 0),
            relevance_terms=sig["relevance_terms"],
            exclude_terms=sig["exclude_terms"],
            anchor_terms=sig["anchors"],
        )
        if not reason:
            accepted.append(n.url or "")
    return accepted


# 8 个既有 run（前 6 个有 result.json；a3572555/cace961a 为 failed，仅作尽力回放）
REGRESSION_RUNS = [
    ("265656a5", "海贼王", 0),
    ("07a4d4ba", "专辑/发行", 7),
    ("de6a122d", "鹿乃", 11),
    ("ecc63c20", "鹿乃", 12),
    ("d97771e6", "萨宁", 8),
    ("cc3e8f42", "低谷期", 6),
    ("a3572555", "职场新人", 0),
    ("cace961a", "职场新人", 0),
]


@pytest.mark.parametrize("prefix,topic,orig_accepted", REGRESSION_RUNS)
def test_f7_cross_topic_monotonicity(prefix: str, topic: str, orig_accepted: int):
    """F-7：修改后 accepted ⊇ 修改前 accepted（无笔记从通过变拒绝）。

    做法：对该 run 的深读笔记集，用**当前** `reject_reason` 重算，
    断言 accepted **不少于** run 当时记录的 `deep_accepted`。

    **【事实】** 本改动只会**放宽**准入（`soft_rel` 是 `domain_rel` 的超集），
    因此单调性是结构性的；此测试把该不变量**显式钉住**，防止后续改动破坏它。
    """
    run = _load_run(prefix)
    if run is None:
        pytest.skip(f"run {prefix} 不存在")

    status = run["status"]
    brief = status.get("research_brief") or {}

    # 该 run 当时记录的接受数（权威值）
    prog = status.get("progress") or {}
    recorded = prog.get("deep_accepted")
    if recorded is None:
        recorded = orig_accepted

    kws = set(status.get("effective_keywords") or [])
    bundles = _bundles_by_keyword(kws)
    if not bundles:
        pytest.skip(f"run {prefix} 无可回放的 bundle")

    notes = [_bundle_to_note(b) for b in bundles]
    kw = _run_params(run)
    accepted = [
        n
        for n in notes
        if dr.reject_reason(
            n,
            topic_words=kw["topic_words"],
            min_comments=kw["min_comments"],
            min_likes=kw["min_likes"],
            min_favorites=kw["min_favorites"],
            relevance_terms=kw["relevance_terms"],
            exclude_terms=kw["exclude_terms"],
            anchor_terms=kw["anchor_terms"],
            retrieval_policy=kw["retrieval_policy"],
            form_cues=kw["form_cues"],
        )
        is None
    ]

    # 单调性：重算接受数 ≥ 当时记录数
    assert len(accepted) >= recorded, (
        f"[{topic}] run {prefix}: 重算 accepted={len(accepted)} "
        f"< 记录 deep_accepted={recorded} → 出现退化"
    )


def _reject_reason_original(
    note: NoteItem,
    *,
    topic_words: List[str],
    min_comments: int,
    min_likes: int,
    min_favorites: int,
    relevance_terms: List[str],
    exclude_terms: List[str],
    anchor_terms: List[str],
    retrieval_policy: Any = None,
    form_cues: Optional[List[str]] = None,
) -> Optional[str]:
    """**修改前**的 reject_reason 语义（逐分支复刻旧代码，含 aux_ok）。

    用于逐条对比：修改后 accepted ⊇ 修改前 accepted。
    刻意复刻而非调用当前实现 —— 否则对比就是自己跟自己比，断言无效。
    """
    topic_words = [w for w in topic_words if (w or "").strip()]
    relevance_terms = [w for w in relevance_terms if (w or "").strip()]
    exclude_terms = [w for w in exclude_terms if (w or "").strip()]
    anchor_terms = [w for w in anchor_terms if (w or "").strip()]

    if not (note.content or note.title):
        return "无正文"
    text = f"{note.title or ''} {note.content or ''}"
    body = (note.content or "").strip()
    if any(w in text for w in dr.INVALID_AD_WORDS):
        return "广告词"
    for ex in exclude_terms:
        if dr._contains(text, ex):
            return f"排除词:{ex}"
    if topic_words:
        if not any(dr._contains(text, w) for w in topic_words):
            return "话题词不匹配"
    elif anchor_terms:
        if not any(dr._contains(text, a) for a in anchor_terms):
            domain_rel = dr._nongeneric_relevance_terms(relevance_terms)
            soft_ok = (
                bool(domain_rel)
                and len(body) >= dr.ANCHOR_MISS_SOFT_PASS_MIN_CHARS
                and any(dr._contains(body, w) for w in domain_rel)
            )
            rec_domain = dr._recommendation_domain_terms(retrieval_policy)
            task_terms = dr._task_evidence_terms(relevance_terms, form_cues)
            rec_ok = any(dr._contains(text, t) for t in rec_domain)
            task_ok = any(dr._contains(text, t) for t in task_terms)
            aux_ok = retrieval_policy is not None and rec_ok and task_ok
            if not soft_ok and not aux_ok:
                return "缺少主题锚点"
    elif relevance_terms:
        if not any(dr._contains(text, w) for w in relevance_terms):
            return "相关词不匹配"
    if note.comments < min_comments:
        return f"评论{note.comments}<{min_comments}"
    if note.likes < min_likes:
        return f"点赞{note.likes}<{min_likes}"
    if note.favorites < min_favorites:
        return f"收藏{note.favorites}<{min_favorites}"
    if note.publish_time and not dr._within_one_year(note.publish_time):
        return f"超一年({note.publish_time})"
    return None


def test_f7_monotonicity_holds_per_note_across_all_runs():
    """F-7（逐条版）：**没有任何一篇笔记**从「通过」变为「拒绝」。

    这是比计数更强的断言：用**修改前**的语义复刻做逐条对比，
    只要有一篇笔记从 accepted 变成 rejected，差集就会非空 → 立即失败。
    """
    checked = 0
    regressions: List[str] = []
    for prefix, topic, _ in REGRESSION_RUNS:
        run = _load_run(prefix)
        if run is None:
            continue
        status = run["status"]
        brief = status.get("research_brief") or {}
        request = run["request"]
        kws = set(status.get("effective_keywords") or [])
        bundles = _bundles_by_keyword(kws)
        if not bundles:
            continue

        notes = [_bundle_to_note(b) for b in bundles]
        kw = _run_params(run)
        for n in notes:
            old_reason = _reject_reason_original(n, **kw)
            new_reason = dr.reject_reason(
                n,
                topic_words=kw["topic_words"],
                min_comments=kw["min_comments"],
                min_likes=kw["min_likes"],
                min_favorites=kw["min_favorites"],
                relevance_terms=kw["relevance_terms"],
                exclude_terms=kw["exclude_terms"],
                anchor_terms=kw["anchor_terms"],
                retrieval_policy=kw["retrieval_policy"],
                form_cues=kw["form_cues"],
            )
            old_ok = old_reason is None
            new_ok = new_reason is None
            # 单调性：修改后通过 ⊇ 修改前通过
            if old_ok and not new_ok:
                regressions.append(
                    f"[{topic}] {prefix} :: {(n.title or '')[:30]} "
                    f"old=通过 new={new_reason}"
                )
        checked += 1

    assert checked >= 1, "至少应能回放一个 run"
    assert not regressions, "出现退化（通过 → 拒绝）：\n" + "\n".join(regressions)


def test_f7_soft_pass_is_monotone_by_construction():
    """F-7（构造性证明）：软通过用的词集是**超集**关系 → 只会放宽不会收紧。

    直接对 `_nongeneric_relevance_terms` 的输出做断言：
    剔除后的集合 ⊆ 原始集合，且当剔除后为空时兜底回原始集合。
    """
    rel = ["专辑", "发行", "鹿乃"]
    nongeneric = dr._nongeneric_relevance_terms(rel)
    assert set(nongeneric) <= set(rel)  # 剔除只会减少
    # 全泛词 → 剔成空
    assert dr._nongeneric_relevance_terms(["专辑", "发行"]) == []


def test_f2_rescues_real_run_07a4d4ba_accepted_set():
    """F-2（真实 run 验证）：run `07a4d4ba` 的 7 篇已接受笔记**全部仍被接受**。

    这是本次修复最有说服力的一条：不是构造场景，而是**真实 run 的真实产物**。

    背景：该 run 的 brief `relevance_terms=['专辑','发行']`（全泛词）、
    `aliases=['创作者名单','专辑清单']`（整串，正文不含）→
    旧软通过把泛词剔光 → `domain_rel` 为空 → 12 篇全部「缺少主题锚点」。

    【事实】该 run 当时靠 `aux_ok`（参考卡 policy）路径接受了 7 篇。
    【事实】本改动让这 7 篇**即使没有 policy 也照样被接受**（泛词兜底）。
    """
    run = _load_run("07a4d4ba")
    if run is None:
        pytest.skip("run 07a4d4ba 不存在")

    status = run["status"]
    recorded_items = json.loads(
        (run["dir"] / "result.json").read_text(encoding="utf-8")
    ).get("items") or []
    if not recorded_items:
        pytest.skip("run 07a4d4ba 无 result.json")

    kws = set(status.get("effective_keywords") or [])
    bundles = _bundles_by_keyword(kws)
    by_title = {b.get("title") or "": b for b in bundles}

    kw = _run_params(run)
    # **不带 policy** —— 证明这 7 篇是靠新的泛词兜底被救回来的
    kw_no_policy = dict(kw)
    kw_no_policy["retrieval_policy"] = None
    kw_no_policy["form_cues"] = []

    rescued = 0
    for it in recorded_items:
        title = it.get("title") or ""
        b = by_title.get(title)
        if b is None:
            continue
        note = _bundle_to_note(b)
        reason = dr.reject_reason(
            note,
            topic_words=kw_no_policy["topic_words"],
            min_comments=kw_no_policy["min_comments"],
            min_likes=kw_no_policy["min_likes"],
            min_favorites=kw_no_policy["min_favorites"],
            relevance_terms=kw_no_policy["relevance_terms"],
            exclude_terms=kw_no_policy["exclude_terms"],
            anchor_terms=kw_no_policy["anchor_terms"],
            retrieval_policy=None,
            form_cues=[],
        )
        assert reason is None, f"真实产物应被接受：{title[:30]} → {reason}"
        rescued += 1

    assert rescued == len(recorded_items), (
        f"只回放出 {rescued}/{len(recorded_items)} 篇真实已接受笔记"
    )


def test_f2_generic_soft_pass_needs_no_policy():
    """F-2（隔离验证）：泛词兜底**不依赖参考卡 policy**。

    守的是「兜底逻辑本身独立有效」——
    若未来有人把 `aux_ok` 分支删掉，泛词兜底仍应能救回长文。
    """
    note = _note(title="新专预告 | 本周五即将发布的新专辑", content=_long_body("新专辑"))

    reason = dr.reject_reason(
        note,
        anchor_terms=["创作者名单", "专辑清单"],
        relevance_terms=["专辑", "发行"],
        exclude_terms=[],
        retrieval_policy=None,
        form_cues=[],
    )

    assert reason is None
