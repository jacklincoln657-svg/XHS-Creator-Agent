import asyncio

"""阶段五 A3：三入口筛选统一（v7 收敛）专项测试。

覆盖 A3-2 验收项：

1. **三入口生产侧筛选机制均为 v7**（源码断言 + 行为级打桩）
   - `_crawl_hybrid` / `_crawl_opencli` / `_crawl_playwright` 全部走共享
     helper `_apply_v7_filter`；入口内不再出现 DeepRank 评分调用。
2. **两旧入口行为级接线测试**（打桩记录实际调用的筛选实现）
3. **无 Brief 防御处理**：`accepted=[]` + `all_failed=True` +
   `research_brief_missing`，**不回退 DeepRank**
4. **`ranked_order` 与原候选顺序一致**：断言传入 == `[c.url for c in ranked]`
5. **min_* 门槛行为不变**：接线层参数透传断言
6. **DeepRank 评分函数无生产调用**（源码 + 全项目引用核对）
7. **`evidence_level` 保留且正常**（生产侧仍使用）
8. **正文兜底处理**：Bundle 只存真实正文；空正文不覆盖已有正文
9. **A1/A2 清理**：死导出已移除，仍有消费方的导出保留

不跑真实采集（真实验收见 A3-3 的独立脚本）。
"""

from __future__ import annotations

import inspect
import re
import warnings
from pathlib import Path

import pytest

from app.models.schemas import NoteItem, ResearchBrief, SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler

ROOT = Path(__file__).resolve().parents[1]


# ── 夹具 ───────────────────────────────────────────────────────────────────


def _brief() -> ResearchBrief:
    return ResearchBrief.model_validate(
        {
            "status": "ready",
            "assistant_reply": "好的，开始搜集素材。",
            "subject": "测试主题",
            "task_goal": "研究测试主题的具体内容",
            "creation_goal": "写一篇测试主题的笔记",
            "content_angle": "关系变化",
            "aliases": ["别名A"],
            "search_keywords": ["测试主题"],
        }
    )


def _note(url: str, *, title: str = "标题", content: str = "正文内容") -> NoteItem:
    return NoteItem(
        title=title,
        content=content,
        author="作者",
        comments=0,
        likes=0,
        favorites=0,
        tags=[],
        publish_time=None,
        url=url,
        content_type="图文",
        keyword_used="kw",
    )


def _url(nid: str) -> str:
    return f"https://www.xiaohongshu.com/explore/{nid}"


def _make_crawler(
    *,
    backend: str = "playwright",
    min_likes: int = 0,
    min_favorites: int = 0,
    min_comments: int = 0,
    target_count: int = 20,
    with_brief: bool = True,
) -> XHSCrawler:
    payload = {
        "keywords": ["测试主题"],
        "skip_intent_gate": True,
        "recall_backend": backend,
        "min_likes": min_likes,
        "min_favorites": min_favorites,
        "min_comments": min_comments,
        "target_count": target_count,
    }
    if with_brief:
        payload["research_brief"] = _brief().model_dump()
    request = SearchCrawlRequest.model_validate(payload)
    return XHSCrawler(request, run_id="test")


# ── 1. 三入口生产侧筛选机制均为 v7 ────────────────────────────────────────


@pytest.mark.parametrize(
    "entry_name",
    ["_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"],
)
def test_all_three_entries_use_shared_v7_helper(entry_name):
    """三个入口全部调用共享 helper `_apply_v7_filter`。"""
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert "_apply_v7_filter(" in src, f"{entry_name} 未接线 v7"
    # 入口内不得直接调用 DeepRank 评分函数
    for fn in ("deeprank_select", "deeprank_score", "reject_reason"):
        assert fn not in src, f"{entry_name} 仍在调用 {fn}"
    # 入口内不得直接调用 select_by_v7（统一收敛到 helper）
    assert "select_by_v7(" not in src


@pytest.mark.parametrize(
    "entry_name",
    ["_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"],
)
def test_all_three_entries_pass_ranked_order_from_prerank(entry_name):
    """`ranked_order` 显式传 PreRank 的 ranked 顺序（platform_order 语义）。

    hybrid 预先算好 `ranked_urls` 再传入；两个旧入口直接内联 `[c.url for c in ranked]`。
    """
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert "ranked_order=" in src
    assert "[c.url for c in ranked]" in src


def test_deeprank_scoring_functions_have_no_production_callers():
    """DeepRank 评分函数在 `app/` 与 `scripts/` 下零**调用**（注释/文档不算）。"""
    import ast

    targets = {"deeprank_select", "deeprank_score", "reject_reason", "collect_matched_terms"}
    offenders = []
    for base in ("app", "scripts"):
        base_dir = ROOT / base
        if not base_dir.exists():
            continue
        for p in base_dir.rglob("*.py"):
            if p.name == "deeprank.py" and p.parent.name == "research":
                continue  # 模块自身定义不计
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    tree = ast.parse(p.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                    if name in targets:
                        offenders.append(
                            f"{p.relative_to(ROOT)}:{node.lineno}: {name}()"
                        )
    assert not offenders, "DeepRank 评分函数仍有生产调用:\n" + "\n".join(offenders)


def test_deeprank_module_marks_scoring_as_retired():
    """`deeprank.py` 顶部 docstring 标注旧评分逻辑已退役、禁止再接入。"""
    from app.services.research import deeprank

    doc = deeprank.__doc__ or ""
    assert "退役" in doc
    assert "禁止" in doc


def test_evidence_level_still_used_by_production():
    """`evidence_level` 保留且生产代码仍在使用（三入口共用）。"""
    from app.services.research.deeprank import evidence_level

    assert evidence_level(0, 10) == "none"
    assert evidence_level(2, 10) == "preliminary"
    assert evidence_level(5, 10) == "sufficient"

    src = inspect.getsource(XHSCrawler)
    assert "evidence_level(len(accepted)" in src


# ── 2. 两旧入口行为级接线测试（打桩） ────────────────────────────────────


@pytest.mark.parametrize("backend", ["opencli", "playwright"])
async def test_legacy_entry_calls_v7_selector_behaviourally(backend, monkeypatch):
    """行为级：旧入口实际调用的筛选实现是 v7（`select_by_v7`）。"""
    import app.services.research.hybrid_material_selector as hms

    calls = {"n": 0, "brief": None, "ranked_order": None}

    class _Sel:
        def __init__(self):
            self.notes = []
            self.observation = type(
                "O",
                (),
                {"to_dict": lambda self: {"all_failed": False, "evaluated_count": 0}},
            )()

    def _fake_select_by_v7(notes, *, brief=None, ranked_order=None, **kw):
        calls["n"] += 1
        calls["brief"] = brief
        calls["ranked_order"] = ranked_order
        return _Sel()

    monkeypatch.setattr(hms, "select_by_v7", _fake_select_by_v7)

    crawler = _make_crawler(backend=backend)
    accepted = asyncio.run(
        crawler._apply_v7_filter(
            [_note(_url("aaaaaaaaaaaaaaaaaaaaaa01"))],
            ranked_order=[_url("aaaaaaaaaaaaaaaaaaaaaa01")],
        )
    )

    assert calls["n"] == 1, "未调用 v7 筛选"
    assert calls["brief"] is not None
    assert calls["ranked_order"] == [_url("aaaaaaaaaaaaaaaaaaaaaa01")]
    assert accepted == []


async def test_v7_filter_passes_min_gates_and_target_count(monkeypatch):
    """接线层参数透传：min_* 与 target_count 原样传给 v7。"""
    import app.services.research.hybrid_material_selector as hms

    seen = {}

    class _Sel:
        def __init__(self):
            self.notes = []
            self.observation = type(
                "O",
                (),
                {"to_dict": lambda self: {"all_failed": False}},
            )()

    def _fake_select_by_v7(notes, *, brief=None, ranked_order=None, **kw):
        seen.update(kw)
        return _Sel()

    monkeypatch.setattr(hms, "select_by_v7", _fake_select_by_v7)

    crawler = _make_crawler(min_likes=11, min_favorites=22, min_comments=33, target_count=7)
    asyncio.run(crawler._apply_v7_filter([_note(_url("aaaaaaaaaaaaaaaaaaaaaa02"))]))

    assert seen["min_likes"] == 11
    assert seen["min_favorites"] == 22
    assert seen["min_comments"] == 33
    assert seen["target_count"] == 7


def test_v7_gate_kwargs_only_keeps_gate_params():
    """`_deeprank_kwargs` 已精简为 `_v7_gate_kwargs`（只留门槛与数量上限）。"""
    crawler = _make_crawler(min_likes=5, target_count=9)
    kwargs = crawler._v7_gate_kwargs()
    assert set(kwargs) == {"min_likes", "min_favorites", "min_comments", "target_count"}
    assert kwargs["min_likes"] == 5
    assert kwargs["target_count"] == 9
    # 旧的词表派生字段已不再提供
    assert not hasattr(XHSCrawler, "_deeprank_kwargs")


# ── 3. 无 Brief 防御 ──────────────────────────────────────────────────────


@pytest.mark.parametrize("backend", ["hybrid", "opencli", "playwright"])
async def test_no_brief_returns_empty_and_flags_failure(backend):
    """无 Brief → accepted=[] + all_failed=True + research_brief_missing。"""
    crawler = _make_crawler(backend=backend, with_brief=False)
    accepted = asyncio.run(crawler._apply_v7_filter([_note(_url("aaaaaaaaaaaaaaaaaaaaaa03"))]))

    assert accepted == []
    obs = crawler._material_gate_obs
    assert obs["all_failed"] is True
    assert obs["error"] == "research_brief_missing"
    assert obs["rejected_count"] == 1
    assert obs["failed_count"] == 1
    # 不回退 DeepRank
    assert crawler._deeprank_obs == {}


async def test_no_brief_does_not_fall_back_to_deeprank(monkeypatch):
    """无 Brief 时**不**调用 DeepRank 评分（不引入第二套语义）。"""
    import app.services.research.deeprank as dr

    called = {"n": 0}
    orig = dr.deeprank_select

    def _boom(*a, **kw):
        called["n"] += 1
        raise AssertionError("无 brief 时不得回退 DeepRank")

    monkeypatch.setattr(dr, "deeprank_select", _boom)
    crawler = _make_crawler(backend="playwright", with_brief=False)
    assert asyncio.run(
        crawler._apply_v7_filter([_note(_url("aaaaaaaaaaaaaaaaaaaaaa04"))])
    ) == []
    assert called["n"] == 0
    monkeypatch.setattr(dr, "deeprank_select", orig)


# ── 4/5. ranked_order 与 min_* 门槛（已在上面覆盖，这里补入口层断言） ─────


@pytest.mark.parametrize(
    "entry_name", ["_crawl_opencli", "_crawl_playwright"]
)
def test_legacy_entry_uses_round_robin_prerank(entry_name):
    """阶段五 A5-2：两个旧入口的 PreRank 改用 round_robin（与 hybrid 对齐）。

    **意图变更（A3 → A5）**：
    - A3 时的意图是"旧入口保留 platform_order 语义，不被 v7 改动"；
    - A5-2 的意图是"**三入口 PreRank 名额分配语义统一**"，修复
      platform_order 在多关键词场景下等价于「第一个搜索词独占全部深读名额」
      （实测龙珠 4 词：deep_read = 20/0/0/0 → 后 3 词召回的 77 篇素材
      从未进入 v7 判断）。

    护栏意图保留：ranked_order 仍显式传 PreRank 后的 ranked 顺序，
    **不得**退化为依赖 notes 自身顺序。
    """
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert '_prerank_with_coverage(deep_quota, mode="round_robin")' in src
    assert "ranked_order=[c.url for c in ranked]" in src
    # 不得回退到 platform_order 截断
    assert "_prerank_with_coverage(deep_quota)" not in src


@pytest.mark.parametrize(
    "entry_name", ["_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"]
)
def test_all_three_entries_use_round_robin(entry_name):
    """阶段五 A5-2：三入口 PreRank 一律 round_robin（关键词覆盖一致）。

    **阶段六 A6-4 修订**：名额来源从 `_deep_quota()`（= max_deep_reads = 40）
    改为 `_candidate_quota_for_v7()`（= 候选池实际规模）——
    A6-4 取消了 PreRank 的 40 篇截断职责。

    **护栏意图不变**：
    - 名额**不得**由 target_count 反推（仍不得出现倍数因子）
    - 仍**不得**退回 platform_order 截断
    """
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert 'mode="round_robin"' in src
    # 阶段六 A6-4：名额取候选池实际规模（不再按 40 截断）
    assert "self._candidate_quota_for_v7()" in src
    # 名额仍不得绑 target_count
    assert "max(self.request.target_count, 1) * 2" not in src
    assert "self._deep_quota()" not in src


# ── 8. 正文兜底处理 ──────────────────────────────────────────────────────


def test_fetch_note_detail_writes_only_real_body_to_bundle():
    """`_fetch_note_detail`：写 Bundle 用 real_body，不是标题兜底后的 body。

    `NoteItem.content` 仍保留标题兜底（语义不变），Bundle 侧只存真实正文。
    """
    src = inspect.getsource(XHSCrawler._fetch_note_detail)
    assert "real_body = content.strip()" in src
    assert "body = real_body or title" in src  # NoteItem 侧语义不变
    assert "raw_content=real_body" in src  # Bundle 侧只存真实正文
    assert "raw_content=body" not in src


def test_deep_fetch_opencli_writes_only_real_body_to_bundle():
    """`_deep_fetch_opencli` 同样：写 Bundle 用 real_body。"""
    src = inspect.getsource(XHSCrawler._deep_fetch_opencli)
    assert 'real_body = (detail.content or "").strip()' in src
    assert "raw_content=real_body" in src
    assert "raw_content=body" not in src


def test_upsert_from_fetch_empty_body_does_not_wipe_existing(tmp_path, monkeypatch):
    """空正文不得覆盖 Bundle 里已有的非空正文。"""
    import app.services.note_bundle_store as nbs

    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    def _patched_note_path(note_id: str):
        safe = nbs.re.sub(r"[^\w\-]", "_", note_id)[:120]
        return notes_dir / f"{safe}.json"

    monkeypatch.setattr(nbs, "NOTES_DIR", notes_dir)
    monkeypatch.setattr(nbs, "note_path", _patched_note_path)

    url = _url("aaaaaaaaaaaaaaaaaaaaaa05")

    nbs.upsert_from_fetch(
        url=url,
        title="标题",
        raw_content="这是真实正文，不该被清空",
        author="作者",
        keyword_used="kw",
    )
    # 再次写入，空正文（模拟本次没抓到正文）
    nbs.upsert_from_fetch(
        url=url,
        title="标题2",
        raw_content="",
        author="作者",
        keyword_used="kw",
    )

    from app.services.note_bundle_store import extract_note_id

    bundle = nbs.load_bundle(extract_note_id(url))
    assert bundle is not None
    assert bundle.raw_content == "这是真实正文，不该被清空"


def test_upsert_from_fetch_non_empty_body_overwrites(tmp_path, monkeypatch):
    """有正文时正常覆盖（保护逻辑不阻断正常更新）。"""
    import app.services.note_bundle_store as nbs

    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    def _patched_note_path(note_id: str):
        safe = nbs.re.sub(r"[^\w\-]", "_", note_id)[:120]
        return notes_dir / f"{safe}.json"

    monkeypatch.setattr(nbs, "NOTES_DIR", notes_dir)
    monkeypatch.setattr(nbs, "note_path", _patched_note_path)

    url = _url("aaaaaaaaaaaaaaaaaaaaaa07")
    nbs.upsert_from_fetch(url=url, title="t", raw_content="第一版正文", author="a")
    nbs.upsert_from_fetch(url=url, title="t", raw_content="第二版正文", author="a")

    bundle = nbs.load_bundle(nbs.extract_note_id(url))
    assert bundle is not None
    assert bundle.raw_content == "第二版正文"


# ── 9. A1/A2 清理 ────────────────────────────────────────────────────────


def test_deeprank_ms_timing_key_removed_and_renamed():
    """阶段五 A3：过时键 `deeprank_ms` 已移除，统一为 `material_gate_ms`。

    背景：旧键名实际计时的是 v7 筛选（DeepRank 已退役），名字与语义不符。
    消费方仅两个测试文件（手写字面量），API schema 用 `Optional[dict]`，
    无固定键契约 → 改名安全。
    """
    import inspect

    from app.services.local_site_crawler_service import XHSCrawler

    src = inspect.getsource(XHSCrawler.__init__)
    assert '"deeprank_ms"' not in src
    assert '"material_gate_ms"' in src

    # 全生产代码不得再写旧键
    prod_src = inspect.getsource(XHSCrawler)
    assert 'self._stage_timings_ms["deeprank_ms"]' not in prod_src


def test_all_three_entries_record_material_gate_timing():
    """三个入口都记录筛选耗时到 `material_gate_ms`。"""
    import inspect

    from app.services.local_site_crawler_service import XHSCrawler

    for name in ("_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"):
        src = inspect.getsource(getattr(XHSCrawler, name))
        assert 'self._stage_timings_ms["material_gate_ms"]' in src, f"{name} 未记录筛选耗时"


def test_dead_exports_removed_from_research_package():
    """A1/A2：`material_gate_select` / `deeprank_select` 死导出已移除。"""
    import app.services.research as research

    assert not hasattr(research, "material_gate_select")
    assert not hasattr(research, "deeprank_select")
    for name in ("material_gate_select", "deeprank_select"):
        assert name not in research.__all__


def test_live_exports_kept_in_research_package():
    """仍有真实消费方的导出必须保留。"""
    import app.services.research as research

    for name in (
        "evidence_level",
        "band_engagement_pool",
        "evaluate_note_llm",
        "prerank_candidates",
        "select_candidates_platform_order",
        "CandidateCard",
        "ResearchStatus",
        "CandidatePool",
        "ResearchBudget",
        "budget_from_tier",
    ):
        assert hasattr(research, name), f"{name} 被误删"
        assert name in research.__all__


def test_research_package_docstring_reflects_v7():
    """`research/__init__.py` 顶部 docstring 反映 v7 现状（不再是 DeepRank）。"""
    import app.services.research as research

    doc = research.__doc__ or ""
    assert "v7" in doc
    assert "DeepRank/后续" not in doc


def test_material_gate_select_candidates_still_importable():
    """被 v7 适配层使用的 `material_gate.select_candidates` 本身未受影响。"""
    from app.services.research.material_gate import select_candidates

    assert callable(select_candidates)
