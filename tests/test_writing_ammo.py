"""写作素材包：构建、降级、长度上限、按需分析上限（Mock）。"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import (
    CommentAnalysisSnapshot,
    ContentGenerateRequest,
    NoteItem,
    TopicGenerateRequest,
)
from app.services.writing_ammo import (
    MAX_CONTENT_EXCERPT,
    MAX_NOTES,
    MAX_ON_DEMAND_ANALYZE,
    MAX_PACK_CHARS,
    WritingAmmoPack,
    build_prompt_block,
    build_writing_ammo,
    rank_notes_for_ammo,
    score_note_relevance,
)


@pytest.fixture(autouse=True)
def _stub_default_body_analyze(monkeypatch):
    """隔离 `build_writing_ammo` 的默认正文分析 LLM 入口。

    `allow_body_analyze` 默认为 True，未显式传 `body_analyze_fn` 时
    `writing_ammo` 会惰性取 `analyze_bundle_body` 并发真实 LLM 请求。
    本文件验证的是素材组装/排序/预算，不是正文语义分析本身，故在
    `body_analysis_service` 这一默认实现处 stub；显式传入
    `body_analyze_fn=` 的用例不受影响（参数优先）。
    """
    from app.models.schemas import NoteBodyAnalysis

    def fake_body(bundle):
        body = str(getattr(bundle, "raw_content", "") or "")
        return NoteBodyAnalysis(
            note_id=str(getattr(bundle, "note_id", "") or ""),
            title=str(getattr(bundle, "title", "") or ""),
            body_chars=len(body),
            body_total_chars=len(body),
            notes="test stub: body analysis isolated",
        )

    monkeypatch.setattr(
        "app.services.body_analysis_service.analyze_bundle_body", fake_body
    )


def _snap(**kw) -> CommentAnalysisSnapshot:
    base = dict(
        discussion_topic="形态讨论",
        consensus="超蓝好看",
        controversy="有人觉得超蓝丑",
        audience_dislikes="讨厌瞎改人设",
        core_viewpoints=["想看自在极意功解析", "关心赛亚人血统"],
        sentiment_trend="友好探讨",
        golden_quotes=["超4也很帅啊"],
    )
    base.update(kw)
    return CommentAnalysisSnapshot(**base)


def _note(nid: str, *, title="t", content="正文" * 30, likes=10) -> NoteItem:
    return NoteItem(
        title=title,
        content=content,
        likes=likes,
        url=f"https://www.xiaohongshu.com/explore/{nid}",
    )


def test_full_bundle_snapshot_used(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    nid = "aaaaaaaaaaaaaaaaaaaaaaaa"
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        title="完整笔记",
        raw_content="这是一段足够长的正文背景用于测试摘录。" * 5,
        comments=[{"text": "评论1", "likes": 9}],
    )
    write_comment_snapshot(nid, _snap())

    analyze = MagicMock()
    pack = build_writing_ammo(
        [_note(nid)],
        analyze_fn=analyze,
        allow_on_demand_analyze=True,
    )
    assert len(pack.notes) == 1
    assert pack.notes[0].has_snapshot is True
    assert pack.notes[0].analyzed_on_demand is False
    assert analyze.call_count == 0
    assert "底下有人在意" in pack.prompt_block or "共鸣" in pack.prompt_block
    assert "里头提到" in pack.prompt_block


def test_raw_comments_on_demand_analyze(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import load_bundle, upsert_from_fetch

    nid = "bbbbbbbbbbbbbbbbbbbbbbbb"
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        title="有评论无快照",
        raw_content="正文背景足够长。" * 10,
        comments=[{"text": "求自在极意功讲解", "likes": 5}],
    )
    assert load_bundle(nid).comment_snapshot is None

    def fake_analyze(comments, *, note_title="", **kw):
        return _snap(discussion_topic="求讲解", core_viewpoints=["自在极意功"])

    pack = build_writing_ammo(
        [_note(nid)],
        analyze_fn=fake_analyze,
        persist_snapshot=True,
    )
    assert pack.on_demand_analyze_count == 1
    assert pack.notes[0].analyzed_on_demand is True
    b2 = load_bundle(nid)
    assert b2 is not None and b2.comment_snapshot is not None


def test_missing_bundle_degrades(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    nid = "cccccccccccccccccccccccc"
    pack = build_writing_ammo(
        [_note(nid, content="仅有 NoteItem 正文" * 20)],
        allow_on_demand_analyze=False,
    )
    assert any("no_bundle" in d for d in pack.degraded)
    assert len(pack.notes) == 1
    assert pack.notes[0].content_excerpt


def test_analyze_fail_does_not_abort(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch

    nid = "dddddddddddddddddddddddd"
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        title="分析会炸",
        raw_content="正文" * 40,
        comments=[{"text": "c1", "likes": 1}],
    )

    def boom(*a, **k):
        raise RuntimeError("llm down")

    pack = build_writing_ammo([_note(nid)], analyze_fn=boom)
    assert any("analyze_fail" in d for d in pack.degraded)
    assert len(pack.notes) == 1  # 仍有正文可写
    assert pack.prompt_block


def test_bad_url_does_not_load_other_notes(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch

    real = "eeeeeeeeeeeeeeeeeeeeeeee"
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{real}",
        title="不该被读到",
        raw_content="机密正文" * 20,
        comments=[{"text": "机密评论", "likes": 1}],
    )
    # 无 explore id 的坏 URL
    bad = NoteItem(title="坏链", content="短", url="https://example.com/not-xhs")
    pack = build_writing_ammo([bad], allow_on_demand_analyze=False)
    assert any("unlinked" in d for d in pack.degraded)
    blob = pack.prompt_block
    assert "机密正文" not in blob
    assert "机密评论" not in blob


def test_length_limits(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    notes = []
    for i in range(5):
        nid = f"{'f' * 22}{i:02d}"
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=f"标题{i}",
            raw_content=("长正文" * 200),
            comments=[{"text": f"评{i}", "likes": 1}],
        )
        write_comment_snapshot(nid, _snap(discussion_topic=f"话题{i}" * 20))
        notes.append(_note(nid, title=f"标题{i}", content="x" * 500))

    pack = build_writing_ammo(notes, allow_on_demand_analyze=False)
    # ⚠️ **S8 批次 4.5 · 修复一**：`MAX_NOTES` 的**篇数截断职责已被取消**
    #    （`writing_ammo.py:50-69`）⇒ 正文**全量接收**，不再截断到 3 篇。
    #    ⇒ 旧断言 `len(pack.notes) <= MAX_NOTES` 已过期（它把"截断"当契约）。
    assert len(pack.notes) == 5
    for n in pack.notes:
        assert len(n.content_excerpt) <= MAX_CONTENT_EXCERPT + 1  # 可能含省略号
    assert len(pack.prompt_block) <= MAX_PACK_CHARS + 50


def test_on_demand_cap(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch

    calls = {"n": 0}

    def fake_analyze(*a, **k):
        calls["n"] += 1
        return _snap()

    notes = []
    for i in range(5):
        nid = f"{'1' * 22}{i:02d}"
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=f"t{i}",
            raw_content="正文" * 30,
            comments=[{"text": "需要分析", "likes": 2}],
        )
        notes.append(_note(nid))

    pack = build_writing_ammo(notes, analyze_fn=fake_analyze, max_notes=5)
    assert calls["n"] <= MAX_ON_DEMAND_ANALYZE
    assert pack.on_demand_analyze_count <= MAX_ON_DEMAND_ANALYZE


def test_legacy_requests_still_valid():
    # 旧调用不传 audience_insights
    t = TopicGenerateRequest(
        summary="s",
        top_keywords=["a"],
        top_tags=[],
        title_patterns=[],
        insight_points=["i"],
    )
    assert t.audience_insights == ""
    c = ContentGenerateRequest(topic="t", reason="r")
    assert c.audience_insights == ""


def test_empty_ammo_pack_dataclass():
    p = WritingAmmoPack()
    d = p.to_dict()
    assert d["prompt_block_chars"] == 0


# ── 相关性排序（主题 vs 受众；无关笔记不得靠前挤占）────────────────────────


def _id(suffix: str) -> str:
    # 24-char hex-like note ids
    return (suffix * 24)[:24]


def test_over_max_notes_prefers_relevant(tmp_path, monkeypatch):
    """超过 3 条时：主题相关笔记**排在前面**，无关笔记在后。

    ⚠️ **S8 批次 4.5 · 修复一**：`MAX_NOTES` 的**篇数截断职责已被取消**
    （`writing_ammo.py:50-69`）⇒ 5 篇**全部进入** `pack.notes`，
    「挤掉无关笔记」这件事**不再发生**。
    ⇒ 本测试改为断言**新的真实契约**：
    **相关笔记的排序位置在前**（`rank_notes_for_ammo` 按相关分降序）。
    """
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    job = _id("a")
    dbz1, dbz2, dbz3 = _id("b"), _id("c"), _id("d")
    specs = [
        (job, "什么时候是最佳的跳槽时机", "职场跳槽年终奖与成长空间"),
        (dbz1, "龙珠超重制版值不值得追", "龙珠超重制修正崩坏画风"),
        (dbz2, "悟空表情不犯傻很难得", "龙珠重制悟空人设讨论"),
        (dbz3, "Z篇硬朗画风对比重制", "龙珠Z画风布罗利配乐争议"),
        (_id("e"), "周末探店火锅推荐", "重庆火锅必点菜清单"),
    ]
    notes = []
    for nid, title, body in specs:
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=title,
            raw_content=body * 8,
            comments=[{"text": "ok", "likes": 1}],
        )
        write_comment_snapshot(nid, _snap(discussion_topic=title[:8]))
        notes.append(_note(nid, title=title, content=body * 8))

    pack = build_writing_ammo(
        notes,
        audience="二次元内容创作者",
        goal="龙珠动画重制讨论",
        allow_on_demand_analyze=False,
    )
    # ⚠️ 不再截断 ⇒ 5 篇全在
    assert len(pack.notes) == 5
    ids = set(pack.selected_note_ids)
    assert ids == {job, dbz1, dbz2, dbz3, _id("e")}
    # ⚠️ **相关笔记必须排在前面**（新的契约）
    ordered = list(pack.selected_note_ids)
    assert ordered.index(dbz1) < ordered.index(job)
    assert ordered.index(dbz2) < ordered.index(job)
    assert ordered.index(dbz3) < ordered.index(job)


def test_irrelevant_front_does_not_crowd_out(tmp_path, monkeypatch):
    """无关笔记排在输入最前，仍不能挤掉主题相关名额。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    job = _id("e")
    fund = _id("h")
    dbz1, dbz2, dbz3 = _id("f"), _id("g"), _id("i")
    rows = [
        (job, "跳槽时机与年终奖", "互联网大厂跳槽攻略职场成长"),
        (fund, "理财基金定投入门", "基金定投收益率与风险"),
        (dbz1, "悟空重制版画风对比Z", "龙珠超重制布罗利画风争议"),
        (dbz2, "龙珠超有必要重制吗", "龙珠重制蓝光修复意义"),
        (dbz3, "超级英雄前情提要画质", "龙珠剧场版画风近年最佳"),
    ]
    for nid, title, body in rows:
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=title,
            raw_content=body * 6,
            comments=[{"text": "c", "likes": 1}],
        )
        write_comment_snapshot(nid, _snap())
    notes = [_note(nid, title=t, content=body * 6) for nid, t, body in rows]
    pack = build_writing_ammo(
        notes,
        audience="二次元爱好者",
        goal="龙珠重制版值不值得看",
        allow_on_demand_analyze=False,
    )
    ids = set(pack.selected_note_ids)
    # ⚠️ **S8 批次 4.5 · 修复一**：不再截断 ⇒ 无关笔记**不再被挤掉**。
    #    本测试改为断言**新的真实契约**：相关笔记排在无关笔记**前面**。
    assert ids == {job, fund, dbz1, dbz2, dbz3}
    ordered = list(pack.selected_note_ids)
    assert ordered.index(dbz1) < ordered.index(job)
    assert ordered.index(dbz2) < ordered.index(job)
    assert ordered.index(dbz3) < ordered.index(job)
    assert ordered.index(dbz1) < ordered.index(fund)


def test_input_order_swap_still_selects_relevant(tmp_path, monkeypatch):
    """对调输入顺序后，明显相关素材仍入选。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    a, b, c = _id("i"), _id("j"), _id("k")
    rows = [
        (a, "职场PUA怎么应对", "领导PUA离职年终奖"),
        (b, "龙珠Z硬朗画风分析", "龙珠超重制是否回归Z"),
        (c, "露营装备清单", "帐篷防潮垫推荐"),
    ]
    for nid, title, body in rows:
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=title,
            raw_content=body * 5,
            comments=[{"text": "x", "likes": 1}],
        )
        write_comment_snapshot(nid, _snap())

    def run(order):
        notes = [_note(nid, title=t, content=body * 5) for nid, t, body in order]
        return build_writing_ammo(
            notes,
            audience="动漫观众",
            goal="龙珠画风",
            allow_on_demand_analyze=False,
        ).selected_note_ids

    ids1 = run(rows)
    ids2 = run(list(reversed(rows)))
    assert b in ids1 and b in ids2


def test_pack_char_cap_keeps_high_relevance_first(tmp_path, monkeypatch):
    """触发总字符上限时，高相关块排在前面得以保留。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot
    from app.services import writing_ammo as wa

    job = _id("m")
    dbz = _id("n")
    filler = "龙珠重制悟空画风Z篇布罗利争议蓝光修复超级英雄前情提要" * 20
    job_body = "跳槽年终奖职场成长互联网大厂" * 20
    for nid, title, body in [
        (job, "跳槽攻略完整版", job_body),
        (dbz, "龙珠超重制深度讨论", filler),
    ]:
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=title,
            raw_content=body,
            comments=[{"text": "评" * 40, "likes": 1}],
        )
        write_comment_snapshot(
            nid,
            _snap(
                discussion_topic=("龙珠重制" if nid == dbz else "跳槽时机") * 15,
                consensus=("Z画风" if nid == dbz else "骑驴找马") * 15,
                controversy=("重制意义" if nid == dbz else "要不要学东西") * 12,
                audience_dislikes=("画风崩坏" if nid == dbz else "领导PUA") * 12,
                core_viewpoints=[("布罗利" if nid == dbz else "年终奖") * 10],
                golden_quotes=[("超级英雄前情" if nid == dbz else "别信温情") * 8],
            ),
        )

    # 跳槽在前；相关排序后龙珠应先进入 prompt
    notes = [
        _note(job, title="跳槽攻略完整版", content=job_body),
        _note(dbz, title="龙珠超重制深度讨论", content=filler),
        _note(_id("o"), title="理财入门", content="基金定投" * 30),
    ]
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{_id('o')}",
        title="理财入门",
        raw_content="基金定投" * 30,
        comments=[{"text": "y", "likes": 1}],
    )
    write_comment_snapshot(_id("o"), _snap(discussion_topic="理财" * 20))

    monkeypatch.setattr(wa, "MAX_PACK_CHARS", 700)
    pack = build_writing_ammo(
        notes,
        audience="二次元",
        goal="龙珠重制",
        allow_on_demand_analyze=False,
        max_notes=3,
    )
    # 高相关来源应出现；整包仍受上限约束
    assert "龙珠" in pack.prompt_block or dbz[:12] in pack.prompt_block
    assert len(pack.prompt_block) <= 700 + 50
    # 若截断发生，低相关「跳槽」不应单独占满前部挤掉龙珠
    assert pack.selected_note_ids[0] == dbz


def test_missing_goal_audience_content_degrades_safely(tmp_path, monkeypatch):
    """缺少主题/受众/部分正文时仍能构建，不抛错。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch

    nid = _id("p")
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        title="有标题",
        raw_content="",
        comments=[],
    )
    pack = build_writing_ammo(
        [_note(nid, title="有标题", content="")],
        audience="",
        goal="",
        allow_on_demand_analyze=False,
    )
    # 可能因过薄被 skip，或仅标题入选；关键是不崩溃
    assert isinstance(pack.prompt_block, str)
    assert pack.degraded  # 至少有 no_comments 或 skip_thin 一类记录


def test_equal_scores_stable_by_input_order():
    """相同分数时按输入下标稳定排序。"""
    n1 = NoteItem(title="完全无关甲", content="xyz", likes=1, url="https://www.xiaohongshu.com/explore/" + _id("q"))
    n2 = NoteItem(title="完全无关乙", content="uvw", likes=1, url="https://www.xiaohongshu.com/explore/" + _id("r"))
    ranked = rank_notes_for_ammo([n1, n2], audience="龙珠悟空", goal="龙珠")
    assert [t[0] for t in ranked] == [0, 1]
    assert score_note_relevance(n1, audience="龙珠", goal="龙珠") == score_note_relevance(
        n2, audience="龙珠", goal="龙珠"
    )


def test_max_notes_and_excerpt_still_enforced(tmp_path, monkeypatch):
    """排序后**摘录长度限制**仍生效；篇数截断已取消（见下）。

    ⚠️ **S8 批次 4.5 · 修复一**：`MAX_NOTES` 的**篇数截断职责已被取消**
    ⇒ 6 篇**全部进入** `pack.notes`，旧断言 `<= MAX_NOTES` 已过期。
    ⇒ 仍生效的契约是：**摘录长度上限** + **相关笔记排在前面**。
    """
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    notes = []
    for i in range(6):
        nid = f"{'2' * 22}{i:02d}"
        title = f"龙珠话题{i}" if i % 2 == 0 else f"跳槽话题{i}"
        body = ("龙珠重制悟空" if i % 2 == 0 else "跳槽年终奖") * 80
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=title,
            raw_content=body,
            comments=[{"text": "c", "likes": 1}],
        )
        write_comment_snapshot(nid, _snap())
        notes.append(_note(nid, title=title, content=body))

    pack = build_writing_ammo(
        notes,
        audience="二次元",
        goal="龙珠",
        allow_on_demand_analyze=False,
    )
    # ⚠️ 不再截断 ⇒ 6 篇全在
    assert len(pack.notes) == 6
    for n in pack.notes:
        assert len(n.content_excerpt) <= MAX_CONTENT_EXCERPT + 1
    # ⚠️ 相关笔记（龙珠）排在无关笔记（跳槽）前面
    ordered = list(pack.selected_note_ids)
    last_dragon = max(ordered.index(f"{'2' * 22}{i:02d}") for i in (0, 2, 4))
    first_job = min(ordered.index(f"{'2' * 22}{i:02d}") for i in (1, 3, 5))
    assert last_dragon < first_job


def test_topic_vs_audience_scoring_components():
    """主题分与受众分可区分：主题词只抬 goal，受众词只抬 audience。"""
    topic_note = NoteItem(
        title="龙珠超重制版画风",
        content="悟空Z篇硬朗",
        likes=1,
        url="https://www.xiaohongshu.com/explore/" + _id("s"),
    )
    audience_note = NoteItem(
        title="大学生租房避坑",
        content="合租合同押金",
        likes=1,
        url="https://www.xiaohongshu.com/explore/" + _id("t"),
    )
    # 主题匹配、受众不匹配
    s_topic = score_note_relevance(
        topic_note, audience="大学生女性", goal="龙珠重制画风"
    )
    s_aud = score_note_relevance(
        audience_note, audience="大学生女性", goal="龙珠重制画风"
    )
    assert s_topic > s_aud
    # 仅受众：大学生笔记应更高
    s2_topic = score_note_relevance(topic_note, audience="大学生女性", goal="")
    s2_aud = score_note_relevance(audience_note, audience="大学生女性", goal="")
    assert s2_aud > s2_topic


if __name__ == "__main__":
    import tempfile

    class MP:
        def setattr(self, name, value):
            import app.services.note_bundle_store as nbs

            if name.endswith("NOTES_DIR"):
                nbs.NOTES_DIR = value

    test_legacy_requests_still_valid()
    test_empty_ammo_pack_dataclass()
    with tempfile.TemporaryDirectory() as td:
        mp = MP()
        p = Path(td)
        test_full_bundle_snapshot_used(p, mp)
        test_raw_comments_on_demand_analyze(p, mp)
        test_missing_bundle_degrades(p, mp)
        test_analyze_fail_does_not_abort(p, mp)
        test_bad_url_does_not_load_other_notes(p, mp)
        test_length_limits(p, mp)
        test_on_demand_cap(p, mp)
    print("WRITING AMMO TESTS PASSED")
