"""阶段四 B：Hybrid v7 单维相关性筛选适配层专项测试。

覆盖：
- 相关性 high/medium/low 的处理
- incomplete / failed 不折算为 low
- unknown 互动候选正常参与 LLM 并可入选
- 显式 min_* 门槛（在相关性判断之后）
- metrics_known=False / None 的区分
- 排序键正确
- stage_a_order 来自 ranked
- 数量上限 min(20, target_count)
- 原 NoteItem 对象身份保持（is 断言）
- Bundle 作为 v7 输入
- 单篇 LLM 失败不影响其他候选
- LLM 全部失败的状态处理
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from app.models.schemas import NoteItem, NoteBundle, NoteMetaMetrics, ResearchBrief
from app.services.note_bundle_store import save_bundle
from app.services.research.hybrid_material_selector import (
    MAX_SELECTION_CAP,
    _apply_explicit_gates,
    _resolve_max_n,
    select_by_v7,
)


# ── 测试夹具 ──────────────────────────────────────────────────────────────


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


def _write_bundle(
    url: str,
    *,
    title: str = "标题",
    content: str = "正文内容",
    likes: int = 0,
    collects: int = 0,
    comments: int = 0,
    metrics_known=None,
) -> str:
    """写一个 Bundle，返回 note_id。"""
    from app.services.note_bundle_store import extract_note_id

    nid = extract_note_id(url, fallback="")
    bundle = NoteBundle(
        note_id=nid,
        title=title,
        url=url,
        author="作者",
        meta_metrics=NoteMetaMetrics(likes=likes, collects=collects, comments=comments),
        raw_content=content,
        metrics_known=metrics_known,
    )
    save_bundle(bundle)
    return nid


def _url(nid: str) -> str:
    return f"https://www.xiaohongshu.com/explore/{nid}"


# ── LLM 桩 ────────────────────────────────────────────────────────────────


def _make_invoke(levels):
    """返回 invoke_fn：按顺序给出 (status, direction_level)。

    ``levels`` 是 ``[(status, level), ...]`` 列表；不足时最后一条复用。
    """
    calls = []

    def _invoke(vars_):
        idx = len(calls)
        calls.append(vars_)
        status, level = levels[min(idx, len(levels) - 1)]
        out = {
            "status": status,
            "direction_level": level,
            "reason": "测试",
            "evidence": "证据",
        }
        return out

    _invoke.calls = calls
    return _invoke


@pytest.fixture(autouse=True)
def _isolate_bundle_dir(tmp_path, monkeypatch):
    """把 Bundle 落盘隔离到临时目录，避免污染真实数据。

    注意：适配层是 ``from ... import load_bundle`` 直接导入，
    所以必须同时 patch 适配层里的引用。
    """
    import app.services.note_bundle_store as store
    import app.services.research.hybrid_material_selector as selector

    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    orig_note_path = store.note_path

    def _patched_note_path(note_id: str):
        safe = store.re.sub(r"[^\w\-]", "_", note_id)[:120]
        return notes_dir / f"{safe}.json"

    monkeypatch.setattr(store, "NOTES_DIR", notes_dir)
    monkeypatch.setattr(store, "note_path", _patched_note_path)
    monkeypatch.setattr(selector, "load_bundle", store.load_bundle)
    monkeypatch.setattr(selector, "extract_note_id", store.extract_note_id)
    yield


# ── 1. 相关性档位处理 ─────────────────────────────────────────────────────


def test_low_is_excluded():
    """low 被排除。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa01")
    _write_bundle(u, content="这是一段具体正文内容")
    n = _note(u)

    sel = select_by_v7(
        [n], brief=_brief(), invoke_fn=_make_invoke([("ok", "low")])
    )
    assert sel.notes == []
    assert sel.observation.low_count == 1
    reasons = [r.get("reason") for r in sel.observation.rejects]
    assert "irrelevant" in reasons


def test_medium_is_kept():
    """medium 被保留。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa02")
    _write_bundle(u, content="这是一段具体正文内容")
    n = _note(u)

    sel = select_by_v7(
        [n], brief=_brief(), invoke_fn=_make_invoke([("ok", "medium")])
    )
    assert len(sel.notes) == 1
    assert sel.notes[0] is n
    assert sel.observation.medium_count == 1


def test_high_is_kept():
    u = _url("aaaaaaaaaaaaaaaaaaaaaa03")
    _write_bundle(u, content="这是一段具体正文内容")
    n = _note(u)

    sel = select_by_v7([n], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")]))
    assert len(sel.notes) == 1
    assert sel.observation.high_count == 1


# ── 2. incomplete / failed 不折算为 low ───────────────────────────────────


def test_incomplete_not_folded_into_low():
    """incomplete 不折算为 low：拒绝原因必须是 eval_incomplete。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa04")
    _write_bundle(u, content="这是一段具体正文内容")
    n = _note(u)

    sel = select_by_v7(
        [n], brief=_brief(), invoke_fn=_make_invoke([("incomplete", None)])
    )
    assert sel.notes == []
    assert sel.observation.incomplete_count == 1
    assert sel.observation.low_count == 0
    reasons = [r.get("reason") for r in sel.observation.rejects]
    assert "eval_incomplete" in reasons
    assert "irrelevant" not in reasons


def test_failed_not_folded_into_low():
    """failed 不折算为 low。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa05")
    _write_bundle(u, content="这是一段具体正文内容")
    n = _note(u)

    sel = select_by_v7(
        [n], brief=_brief(), invoke_fn=_make_invoke([("failed", None)])
    )
    assert sel.notes == []
    assert sel.observation.failed_count == 1
    assert sel.observation.low_count == 0
    reasons = [r.get("reason") for r in sel.observation.rejects]
    assert "eval_failed" in reasons
    assert "irrelevant" not in reasons


def test_llm_exception_becomes_failed_not_low():
    """LLM 抛异常 → failed（不伪装成 low，也不删除其它候选）。"""
    u1 = _url("aaaaaaaaaaaaaaaaaaaaaa06")
    u2 = _url("aaaaaaaaaaaaaaaaaaaaaa07")
    _write_bundle(u1, content="正文一")
    _write_bundle(u2, content="正文二")
    n1, n2 = _note(u1), _note(u2)

    calls = {"n": 0}

    def _invoke(vars_):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("LLM 炸了")
        return {"status": "ok", "direction_level": "high", "reason": "", "evidence": ""}

    sel = select_by_v7([n1, n2], brief=_brief(), invoke_fn=_invoke)
    # 单篇失败不影响其它候选
    assert len(sel.notes) == 1
    assert sel.notes[0] is n2
    assert sel.observation.failed_count == 1
    assert sel.observation.high_count == 1


def test_all_failed_is_flagged():
    """全部 LLM 失败 → all_failed=True（不得伪装成"全部不相关"）。"""
    u1 = _url("aaaaaaaaaaaaaaaaaaaaaa08")
    u2 = _url("aaaaaaaaaaaaaaaaaaaaaa09")
    _write_bundle(u1, content="正文一")
    _write_bundle(u2, content="正文二")

    sel = select_by_v7(
        [_note(u1), _note(u2)],
        brief=_brief(),
        invoke_fn=_make_invoke([("failed", None)]),
    )
    assert sel.notes == []
    assert sel.observation.all_failed is True
    assert sel.observation.failed_count == 2
    assert sel.observation.low_count == 0


# ── 3. unknown 互动候选 ───────────────────────────────────────────────────


def test_unknown_metrics_participates_in_llm():
    """metrics_known=False → 互动三项 None，但**仍参与** LLM 判断。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa10")
    _write_bundle(u, content="这是一段具体正文内容", metrics_known=False)
    n = _note(u)

    invoke = _make_invoke([("ok", "high")])
    sel = select_by_v7([n], brief=_brief(), invoke_fn=invoke)
    # 确实调用了 LLM
    assert len(invoke.calls) == 1
    assert sel.observation.evaluated_count == 1
    assert sel.observation.unknown_metrics_count == 1


def test_unknown_can_be_selected_without_min_gates():
    """无 min_* 时 unknown 可以正常入选。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa11")
    _write_bundle(u, content="这是一段具体正文内容", metrics_known=False)
    n = _note(u)

    sel = select_by_v7([n], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")]))
    assert len(sel.notes) == 1
    assert sel.notes[0] is n


def test_unknown_ranked_after_known_engagement():
    """unknown 互动排在已知互动之后。"""
    u_high = _url("aaaaaaaaaaaaaaaaaaaaaa12")
    u_unknown = _url("aaaaaaaaaaaaaaaaaaaaaa13")
    _write_bundle(u_high, content="正文一", likes=999, collects=999, comments=999,
                  metrics_known=True)
    _write_bundle(u_unknown, content="正文二", metrics_known=False)
    n_high, n_unknown = _note(u_high), _note(u_unknown)

    sel = select_by_v7(
        [n_unknown, n_high],  # 故意让 unknown 在前
        brief=_brief(),
        invoke_fn=_make_invoke([("ok", "high")]),
    )
    assert len(sel.notes) == 2
    # 已知互动在前，unknown 在后
    assert sel.notes[0] is n_high
    assert sel.notes[1] is n_unknown


def test_unknown_never_treated_as_zero_for_gate():
    """unknown 不得被当成真实 0。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa14")
    _write_bundle(u, content="这是一段具体正文内容", metrics_known=False)
    n = _note(u)

    sel = select_by_v7(
        [n],
        brief=_brief(),
        invoke_fn=_make_invoke([("ok", "high")]),
        min_likes=1,  # 即使门槛是 1，unknown 也不能满足
    )
    assert sel.notes == []
    assert sel.observation.gate_rejected_count == 1
    reasons = [r.get("reason") for r in sel.observation.rejects]
    assert "engagement_gate" in reasons


# ── 4. metrics_known=None 保持历史兼容 ───────────────────────────────────


def test_metrics_known_none_keeps_legacy_behavior():
    """metrics_known=None（历史 Bundle）→ 按数值处理，不误判 unknown。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa15")
    _write_bundle(u, content="这是一段具体正文内容", likes=50, collects=30,
                  comments=10, metrics_known=None)
    n = _note(u)

    sel = select_by_v7(
        [n], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")])
    )
    assert sel.observation.unknown_metrics_count == 0
    # 按数值处理 → 满足 min_likes=10
    sel2 = select_by_v7(
        [n],
        brief=_brief(),
        invoke_fn=_make_invoke([("ok", "high")]),
        min_likes=10,
    )
    assert len(sel2.notes) == 1


# ── 5. 显式 min_* 门槛 ────────────────────────────────────────────────────


def test_explicit_min_gate_uses_bundle_values():
    """显式 min_* 按 Bundle 数值执行门槛。"""
    u_ok = _url("aaaaaaaaaaaaaaaaaaaaaa16")
    u_low = _url("aaaaaaaaaaaaaaaaaaaaaa17")
    _write_bundle(u_ok, content="正文一", likes=100, collects=100, comments=100,
                  metrics_known=True)
    _write_bundle(u_low, content="正文二", likes=1, collects=100, comments=100,
                  metrics_known=True)

    sel = select_by_v7(
        [_note(u_ok), _note(u_low)],
        brief=_brief(),
        invoke_fn=_make_invoke([("ok", "high")]),
        min_likes=10,
    )
    assert len(sel.notes) == 1
    assert sel.notes[0].url == u_ok
    assert sel.observation.gate_rejected_count == 1


def test_min_gate_applies_after_relevance():
    """门槛在相关性判断**之后**：low 的候选不进入门槛统计。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa18")
    _write_bundle(u, content="正文一", likes=0, collects=0, comments=0,
                  metrics_known=True)

    sel = select_by_v7(
        [_note(u)],
        brief=_brief(),
        invoke_fn=_make_invoke([("ok", "low")]),
        min_likes=10,
    )
    assert sel.notes == []
    # 门槛没有被触发（该候选在相关性阶段已被排除）
    assert sel.observation.gate_rejected_count == 0
    assert sel.observation.low_count == 1


def test_gate_rejection_uses_deeprank_comparison_semantics():
    """门槛比较方式与 DeepRank 一致（< 判定）。"""
    # DeepRank: note.likes < min_likes → 拒绝
    assert (
        _apply_explicit_gates(
            {"likes": 9, "collects": None, "comments": None},
            min_likes=10, min_favorites=0, min_comments=0,
        )
        == "点赞9<10"
    )
    # 等于门槛时通过
    assert (
        _apply_explicit_gates(
            {"likes": 10, "collects": None, "comments": None},
            min_likes=10, min_favorites=0, min_comments=0,
        )
        is None
    )


# ── 6. 阶段四 B.1：min_* 门槛必须先于数量截断 ─────────────────────────────


def test_min_gate_runs_before_quantity_truncation():
    """阶段四 B.1 核心场景。

    target_count=3。
    A、B、C：相关性合格，但**不满足** min_likes。
             但它们的收藏/评论很高 → v7 整体互动档为 high → **排在最前**。
    D、E、F：相关性合格，**满足** min_likes（点赞高）。

    旧顺序（截断先于门槛）：v7 先选 A,B,C → 门槛淘汰 3 篇 → 结果 0 篇。
    正确顺序（门槛先于截断）：A,B,C 被门槛淘汰 → D,E,F 补位 → 结果 3 篇。
    """
    urls = []
    # A/B/C：点赞低（不达标）但收藏评论极高 → 整体互动档 high
    for i in range(3):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaG{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=1, collects=999, comments=999,
                      metrics_known=True)
    # D/E/F：点赞高（达标）但收藏评论低 → 整体互动档较低
    for i in range(3):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaH{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=999, collects=1, comments=1,
                      metrics_known=True)

    notes = [_note(u) for u in urls]
    # 全部相关性合格
    seq = _make_invoke([("ok", "high")])

    sel = select_by_v7(
        notes,
        brief=_brief(),
        target_count=3,
        min_likes=50,
        invoke_fn=seq,
    )

    # 预期：D、E、F 入选（补位成功），不是空列表
    assert len(sel.notes) == 3
    assert [n.url for n in sel.notes] == urls[3:]
    # 门槛拒绝了前 3 篇
    assert sel.observation.gate_rejected_count == 3
    # over_cap 只统计通过相关性与门槛后仍超上限的候选 → 这里为 0
    assert sel.observation.over_cap_count == 0


def test_min_gate_before_truncation_does_not_lose_slots():
    """被门槛淘汰的候选不占用名额：总数正确。"""
    urls = []
    for i in range(3):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaJ{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=1, collects=999, comments=999,
                      metrics_known=True)
    for i in range(3):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaK{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=999, collects=1, comments=1,
                      metrics_known=True)

    sel = select_by_v7(
        [_note(u) for u in urls],
        brief=_brief(),
        target_count=3,
        min_likes=50,
        invoke_fn=_make_invoke([("ok", "high")]),
    )
    assert len(sel.notes) == 3
    assert all(n.url in urls[3:] for n in sel.notes)


def test_over_cap_counted_only_after_gate_pass():
    """over_cap_count 只统计通过相关性与 min_* 条件后仍超上限的候选。"""
    urls = []
    # 2 篇不达标（点赞低但收藏评论高 → v7 档位靠前，会占名额）
    for i in range(2):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaL{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=1, collects=999, comments=999,
                      metrics_known=True)
    # 5 篇达标（点赞高但收藏评论低 → 通过门槛后超上限）
    for i in range(5):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaM{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=999, collects=1, comments=1,
                      metrics_known=True)

    sel = select_by_v7(
        [_note(u) for u in urls],
        brief=_brief(),
        target_count=2,
        min_likes=50,
        invoke_fn=_make_invoke([("ok", "high")]),
    )
    assert len(sel.notes) == 2
    # 门槛淘汰 2 篇
    assert sel.observation.gate_rejected_count == 2
    # 通过门槛的 5 篇里，超出 max_n=2 的 3 篇记 over_cap
    assert sel.observation.over_cap_count == 3
    reasons = [r.get("reason") for r in sel.observation.rejects]
    assert reasons.count("engagement_gate") == 2
    assert reasons.count("over_cap") == 3


def test_incomplete_and_failed_not_counted_as_gate_rejected():
    """incomplete / failed 不算作 min_* 拒绝（它们不进入门槛）。"""
    urls = []
    for i in range(3):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaM{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=1, collects=1, comments=1,
                      metrics_known=True)

    # 第 1 篇 incomplete，第 2 篇 failed，第 3 篇 ok(low)
    seq = _make_invoke([("incomplete", None), ("failed", None), ("ok", "low")])
    sel = select_by_v7(
        [_note(u) for u in urls],
        brief=_brief(),
        target_count=10,
        min_likes=50,
        invoke_fn=seq,
    )
    assert sel.notes == []
    # 门槛一次都没触发（3 篇都没到门槛这一步）
    assert sel.observation.gate_rejected_count == 0
    assert sel.observation.incomplete_count == 1
    assert sel.observation.failed_count == 1
    assert sel.observation.low_count == 1
    reasons = [r.get("reason") for r in sel.observation.rejects]
    assert "eval_incomplete" in reasons
    assert "eval_failed" in reasons
    assert "irrelevant" in reasons
    assert "engagement_gate" not in reasons


def test_no_min_gate_behavior_unchanged_by_b1():
    """无 min_* 时，排序与入选行为与 B.1 修正前一致（不受影响）。"""
    urls = []
    for i, likes in enumerate([500, 400, 300, 200, 100], start=1):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaaN{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=likes, collects=likes, comments=likes,
                      metrics_known=True)

    sel = select_by_v7(
        [_note(u) for u in urls],
        brief=_brief(),
        target_count=3,
        invoke_fn=_make_invoke([("ok", "high")]),
    )
    assert len(sel.notes) == 3
    # 互动高的排前
    assert [n.url for n in sel.notes] == urls[:3]
    assert sel.observation.gate_rejected_count == 0
    assert sel.observation.over_cap_count == 2


def test_unknown_still_rejected_by_gate_before_truncation():
    """unknown 仍参与 LLM，且在门槛处被拒（不占名额，可被后续候选补位）。"""
    u_unknown = _url("aaaaaaaaaaaaaaaaaaaaaaP1")
    u_ok = _url("aaaaaaaaaaaaaaaaaaaaaaP2")
    _write_bundle(u_unknown, content="正文一", metrics_known=False)
    _write_bundle(u_ok, content="正文二", likes=100, collects=100, comments=100,
                  metrics_known=True)

    sel = select_by_v7(
        [_note(u_unknown), _note(u_ok)],
        brief=_brief(),
        target_count=1,
        min_likes=10,
        invoke_fn=_make_invoke([("ok", "high")]),
    )
    # unknown 被门槛淘汰 → u_ok 补位
    assert len(sel.notes) == 1
    assert sel.notes[0].url == u_ok
    assert sel.observation.gate_rejected_count == 1
    # unknown 确实参与了 LLM 判断
    assert sel.observation.evaluated_count == 2
    assert sel.observation.unknown_metrics_count == 1


def test_original_object_identity_preserved_after_b1():
    """B.1 修正后仍保持原 NoteItem 对象身份。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaaQ1")
    _write_bundle(u, content="正文", likes=100, collects=100, comments=100,
                  metrics_known=True)
    n = _note(u)

    sel = select_by_v7(
        [n], brief=_brief(), target_count=5, min_likes=10,
        invoke_fn=_make_invoke([("ok", "high")]),
    )
    assert len(sel.notes) == 1
    assert sel.notes[0] is n


# ── 6. 排序键 ────────────────────────────────────────────────────────────


def test_sorting_keys_engagement_then_direction_then_order():
    """排序：(互动档, 相关档, stage_a_order)。"""
    # 4 篇：互动档 / 相关档各异
    u_a = _url("aaaaaaaaaaaaaaaaaaaaaa20")  # 互动 high, dir high
    u_b = _url("aaaaaaaaaaaaaaaaaaaaaa21")  # 互动 high, dir medium
    u_c = _url("aaaaaaaaaaaaaaaaaaaaaa22")  # 互动 low,  dir high
    u_d = _url("aaaaaaaaaaaaaaaaaaaaaa23")  # 互动 high, dir high（序在后）

    for u, likes in ((u_a, 500), (u_b, 500), (u_c, 1), (u_d, 500)):
        _write_bundle(u, content="正文", likes=likes, collects=likes, comments=likes,
                      metrics_known=True)

    seq = _make_invoke([("ok", "high"), ("ok", "medium"), ("ok", "high"), ("ok", "high")])
    notes = [_note(u_a), _note(u_b), _note(u_c), _note(u_d)]
    sel = select_by_v7(notes, brief=_brief(), invoke_fn=seq)
    urls = [n.url for n in sel.notes]
    # a(high,high) 与 d(high,high) 按 stage_a_order 在前；b(high,medium) 次之；c(low,*) 最后
    assert urls.index(u_a) < urls.index(u_b)
    assert urls.index(u_b) < urls.index(u_c)
    assert urls.index(u_a) < urls.index(u_d)


def test_medium_with_high_engagement_beats_high_with_low_engagement():
    """medium+高互动 优先于 high+低互动（先保证相关，再优先表现好的）。"""
    u_m_hi = _url("aaaaaaaaaaaaaaaaaaaaaa24")
    u_h_lo = _url("aaaaaaaaaaaaaaaaaaaaaa25")
    _write_bundle(u_m_hi, content="正文一", likes=900, collects=900, comments=900,
                  metrics_known=True)
    _write_bundle(u_h_lo, content="正文二", likes=1, collects=1, comments=1,
                  metrics_known=True)

    seq = _make_invoke([("ok", "medium"), ("ok", "high")])
    sel = select_by_v7(
        [_note(u_m_hi), _note(u_h_lo)], brief=_brief(), invoke_fn=seq
    )
    assert sel.notes[0].url == u_m_hi


# ── 7. stage_a_order 来自 ranked ─────────────────────────────────────────


def test_stage_a_order_comes_from_ranked_order():
    """stage_a_order 显式来自 ranked 顺序，不依赖 notes 顺序。"""
    u1 = _url("aaaaaaaaaaaaaaaaaaaaaa30")
    u2 = _url("aaaaaaaaaaaaaaaaaaaaaa31")
    for u in (u1, u2):
        _write_bundle(u, content="正文", likes=100, collects=100, comments=100,
                      metrics_known=True)

    # notes 顺序 [u2, u1]，ranked 顺序 [u1, u2]
    seq = _make_invoke([("ok", "high"), ("ok", "high")])
    sel = select_by_v7(
        [_note(u2), _note(u1)],
        brief=_brief(),
        ranked_order=[u1, u2],
        invoke_fn=seq,
    )
    orders = {s["url"]: s["stage_a_order"] for s in sel.observation.selected}
    assert orders[u1] == 0
    assert orders[u2] == 1


def test_ranked_order_controls_tiebreak():
    """同互动档 + 同相关档 → 按 ranked 顺序。"""
    u1 = _url("aaaaaaaaaaaaaaaaaaaaaa32")
    u2 = _url("aaaaaaaaaaaaaaaaaaaaaa33")
    for u in (u1, u2):
        _write_bundle(u, content="正文", likes=100, collects=100, comments=100,
                      metrics_known=True)

    seq = _make_invoke([("ok", "high"), ("ok", "high")])
    sel = select_by_v7(
        [_note(u1), _note(u2)],
        brief=_brief(),
        ranked_order=[u2, u1],
        invoke_fn=seq,
    )
    assert [n.url for n in sel.notes] == [u2, u1]


# ── 8. 数量上限 ───────────────────────────────────────────────────────────


def test_max_n_is_min_20_and_target_count():
    """max_n = min(20, target_count)。"""
    assert _resolve_max_n(20) == 20
    assert _resolve_max_n(5) == 5
    assert _resolve_max_n(50) == MAX_SELECTION_CAP == 20
    assert _resolve_max_n(None) == MAX_SELECTION_CAP
    # 防御性下限（schema 本身 ge=1）
    assert _resolve_max_n(0) == 1
    assert _resolve_max_n(-5) == 1


def test_selection_capped_at_max_n():
    """超过 max_n 时截断，不凑数。"""
    urls = []
    for i in range(25):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaa4{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=100, collects=100, comments=100,
                      metrics_known=True)

    seq = _make_invoke([("ok", "high")])
    sel = select_by_v7(
        [_note(u) for u in urls],
        brief=_brief(),
        target_count=8,
        invoke_fn=seq,
    )
    assert len(sel.notes) == 8
    assert sel.observation.over_cap_count == 17


def test_fewer_than_max_not_padded():
    """少于上限时不凑数。"""
    urls = []
    for i in range(3):
        u = _url(f"aaaaaaaaaaaaaaaaaaaaaa5{i:02d}")
        urls.append(u)
        _write_bundle(u, content="正文", likes=100, collects=100, comments=100,
                      metrics_known=True)

    seq = _make_invoke([("ok", "high")])
    sel = select_by_v7(
        [_note(u) for u in urls], brief=_brief(), target_count=20, invoke_fn=seq
    )
    assert len(sel.notes) == 3


# ── 9. 原对象身份 ─────────────────────────────────────────────────────────


def test_returns_original_noteitem_objects():
    """返回的是**原 NoteItem 对象**（is 身份断言），不复制、不重建。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa60")
    _write_bundle(u, content="正文")
    n = _note(u)

    sel = select_by_v7([n], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")]))
    assert len(sel.notes) == 1
    assert sel.notes[0] is n


def test_duplicate_urls_are_deduped_with_observation():
    """重复 URL → 明确观测，不产生重复入选。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa61")
    _write_bundle(u, content="正文")
    n1, n2 = _note(u), _note(u)

    seq = _make_invoke([("ok", "high")])
    sel = select_by_v7([n1, n2], brief=_brief(), invoke_fn=seq)
    assert len(sel.notes) == 1
    assert sel.observation.duplicate_url_count == 1


def test_missing_url_is_observed():
    """无 URL → 观测计数，不崩溃。"""
    n = NoteItem(
        title="无 URL", content="正文", author=None, comments=0, likes=0,
        favorites=0, tags=[], publish_time=None, url=None, content_type="图文",
        keyword_used="kw",
    )
    sel = select_by_v7([n], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")]))
    assert sel.notes == []
    assert sel.observation.lookup_failed_count == 1


# ── 10. Bundle 作为 v7 输入 ───────────────────────────────────────────────


def test_bundle_content_is_used_as_llm_input():
    """LLM 收到的正文来自 Bundle（清洗后），不是 NoteItem.content。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa70")
    _write_bundle(u, title="Bundle 标题", content="Bundle 正文内容")
    n = _note(u, title="NoteItem 标题", content="NoteItem 未清洗正文")

    invoke = _make_invoke([("ok", "high")])
    select_by_v7([n], brief=_brief(), invoke_fn=invoke)
    sent = invoke.calls[0]
    assert sent["title"] == "Bundle 标题"
    assert "Bundle 正文内容" in sent["body"]
    assert "NoteItem 未清洗正文" not in sent["body"]


def test_llm_input_excludes_engagement():
    """LLM 输入不含任何互动数据。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa71")
    _write_bundle(u, content="正文", likes=999, collects=999, comments=999,
                  metrics_known=True)
    n = _note(u)

    invoke = _make_invoke([("ok", "high")])
    select_by_v7([n], brief=_brief(), invoke_fn=invoke)
    sent = invoke.calls[0]
    for key in ("likes", "collects", "comments", "engagement", "favorites"):
        assert key not in sent


def test_brief_fields_are_passed_to_llm():
    """Brief 的 task_goal / content_angle 等进入 LLM 输入。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa72")
    _write_bundle(u, content="正文")
    n = _note(u)

    invoke = _make_invoke([("ok", "high")])
    select_by_v7([n], brief=_brief(), invoke_fn=invoke)
    sent = invoke.calls[0]
    assert sent["task_goal"] == "研究测试主题的具体内容"
    assert sent["content_angle"] == "关系变化"
    assert sent["creation_goal"] == "写一篇测试主题的笔记"


def test_missing_bundle_is_incomplete_not_low():
    """Bundle 缺失 → incomplete（不伪装成 low）。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa73")
    n = _note(u)  # 不写 Bundle

    sel = select_by_v7([n], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")]))
    assert sel.notes == []
    assert sel.observation.bundle_missing_count == 1
    assert sel.observation.incomplete_count == 1
    assert sel.observation.low_count == 0


# ── 11. 观测字段 ─────────────────────────────────────────────────────────


def test_observation_has_all_required_fields():
    """观测字段齐备。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa80")
    _write_bundle(u, content="正文")
    sel = select_by_v7([_note(u)], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")]))
    d = sel.observation.to_dict()
    for key in (
        "evaluated_count", "selected_count", "rejected_count",
        "high_count", "medium_count", "low_count",
        "incomplete_count", "failed_count", "over_cap_count",
        "unknown_metrics_count", "material_gate_elapsed_sec",
    ):
        assert key in d, key


def test_observation_records_per_note_elapsed():
    """逐篇 LLM 耗时被记录。"""
    u = _url("aaaaaaaaaaaaaaaaaaaaaa81")
    _write_bundle(u, content="正文")
    sel = select_by_v7([_note(u)], brief=_brief(), invoke_fn=_make_invoke([("ok", "high")]))
    per_note = sel.observation.per_note_elapsed_ms
    assert len(per_note) == 1
    assert per_note[0]["url"] == u
    assert per_note[0]["elapsed_ms"] >= 0


# ── 12. 接线边界（源码断言）────────────────────────────────────────────────


def test_all_entries_use_v7():
    """阶段五 A3：三个入口**全部**改用 v7（不再有 DeepRank 筛选入口）。"""
    from app.services.local_site_crawler_service import XHSCrawler

    hybrid_src = inspect.getsource(XHSCrawler._crawl_hybrid)
    opencli_src = inspect.getsource(XHSCrawler._crawl_opencli)
    playwright_src = inspect.getsource(XHSCrawler._crawl_playwright)

    for name, src in (
        ("hybrid", hybrid_src),
        ("opencli", opencli_src),
        ("playwright", playwright_src),
    ):
        assert "_apply_v7_filter(" in src, f"{name} 入口未调用 _apply_v7_filter"
        assert "deeprank_select(" not in src, f"{name} 入口仍在调 deeprank_select"


def test_v7_filter_helper_is_shared_by_all_entries():
    """三个入口共用同一个 v7 筛选实现（不各自复制一套）。"""
    from app.services.local_site_crawler_service import XHSCrawler

    helper = inspect.getsource(XHSCrawler._apply_v7_filter)
    # 唯一实现：真正的 v7 调用只在 helper 里
    assert "select_by_v7(" in helper
    for name in ("_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"):
        src = inspect.getsource(getattr(XHSCrawler, name))
        assert "select_by_v7(" not in src, f"{name} 自行实现了 v7 调用"


def test_v7_core_files_unchanged():
    """v7 核心（material_gate.py / Prompt）未被修改。"""
    gate = Path("app/services/research/material_gate.py").read_text(encoding="utf-8")
    prompt = Path("app/prompts/material_gate_prompt.txt").read_text(encoding="utf-8")

    # 关键 v7 语义仍在
    assert "material_gate_v7_relevance_only" in gate
    assert "_ELIGIBLE_DIRECTION" in gate
    assert "def select_candidates(" in gate
    assert "def evaluate_bundle_llm(" in gate
    assert "def metrics_from_bundle(" in gate
    # Prompt 未被阶段四 B 改动（仍是 v7 单维相关性）
    assert "material_gate_v7_relevance_only" not in prompt  # 版本号在 py 里
    assert "direction_level" in prompt
    assert "content_value_level" not in prompt


def test_deeprank_module_unchanged():
    """deeprank.py 未被修改。"""
    from app.services.research import deeprank

    src = inspect.getsource(deeprank)
    assert "metrics_known" not in src
    assert "select_by_v7" not in src
    assert "material_gate" not in src


def test_comment_fetcher_untouched():
    """评论采集器未被修改。"""
    src = Path(
        "app/services/research/hybrid_comment_fetcher.py"
    ).read_text(encoding="utf-8")
    assert "note.comments = max(cur, len(raw_rows))" in src
    assert "select_by_v7" not in src


# ── 13. 集成测试：_crawl_hybrid 接线 ───────────────────────────────────────


def _make_crawler(tmp_path, monkeypatch, *, min_likes=0, target_count=20):
    """构造一个最小可用的 XHSCrawler（不启动浏览器）。"""
    from app.models.schemas import SearchCrawlRequest
    from app.services.local_site_crawler_service import XHSCrawler

    brief = _brief()
    request = SearchCrawlRequest.model_validate(
        {
            "keywords": ["测试主题"],
            "research_brief": brief.model_dump(),
            "skip_intent_gate": True,
            "recall_backend": "hybrid",
            "min_likes": min_likes,
            "target_count": target_count,
        }
    )
    crawler = XHSCrawler(request, run_id="test")
    return crawler


def test_hybrid_uses_v7_selector_and_keeps_items_contract():
    """_crawl_hybrid 使用 v7；items 契约不变。

    阶段五 A3：v7 调用收敛到共享 helper `_apply_v7_filter`，
    入口内不再直接出现 `select_by_v7(`。
    """
    from app.models.schemas import SearchCrawlResponse

    src = inspect.getsource(
        __import__(
            "app.services.local_site_crawler_service", fromlist=["XHSCrawler"]
        ).XHSCrawler._crawl_hybrid
    )
    assert "_apply_v7_filter(" in src
    # items 仍由 self.collected 构成
    assert "self.collected = accepted" in src
    # 评论采集位置不变（仍在筛选之后）
    assert src.index("_apply_v7_filter(") < src.index(
        "_fetch_comments_for_selected(accepted)"
    )


def test_comment_fetcher_receives_v7_sorted_original_objects():
    """评论采集器收到 v7 排序后的**原始 NoteItem 对象**。"""
    import asyncio

    from app.services.local_site_crawler_service import XHSCrawler

    crawler = XHSCrawler.__new__(XHSCrawler)
    crawler._comment_fetch_obs = {}
    crawler._on_progress = None
    crawler.budget = type(
        "B", (), {"max_comment_reads": 6, "comment_reads_used": 0}
    )()

    received = []

    class _FakeFetcher:
        def __init__(self, **kw):
            pass

        async def fetch_for_selected(self, notes, *, max_reads):
            received.append(list(notes))
            from app.services.research.hybrid_comment_fetcher import (
                CommentFetchStats,
            )

            return CommentFetchStats(candidates=len(notes))

    import app.services.research.hybrid_comment_fetcher as cf

    orig = cf.HybridCommentFetcher
    cf.HybridCommentFetcher = _FakeFetcher
    try:
        n1 = _note(_url("aaaaaaaaaaaaaaaaaaaaaa90"))
        n2 = _note(_url("aaaaaaaaaaaaaaaaaaaaaa91"))
        asyncio.run(crawler._fetch_comments_for_selected([n1, n2]))
    finally:
        cf.HybridCommentFetcher = orig

    assert len(received) == 1
    got = received[0]
    # 身份保持：同一批对象，顺序保持
    assert got[0] is n1
    assert got[1] is n2


def test_comment_failure_does_not_remove_items():
    """评论采集失败不删除 items。"""
    import asyncio

    from app.services.local_site_crawler_service import XHSCrawler

    crawler = XHSCrawler.__new__(XHSCrawler)
    crawler._comment_fetch_obs = {}
    crawler._on_progress = None
    crawler.budget = type(
        "B", (), {"max_comment_reads": 6, "comment_reads_used": 0}
    )()

    class _BoomFetcher:
        def __init__(self, **kw):
            pass

        async def fetch_for_selected(self, notes, *, max_reads):
            raise RuntimeError("评论炸了")

    import app.services.research.hybrid_comment_fetcher as cf

    orig = cf.HybridCommentFetcher
    cf.HybridCommentFetcher = _BoomFetcher
    try:
        notes = [_note(_url("aaaaaaaaaaaaaaaaaaaaaa92"))]
        stats = asyncio.run(crawler._fetch_comments_for_selected(notes))
    finally:
        cf.HybridCommentFetcher = orig

    # 失败被吞掉，列表未被修改
    assert len(notes) == 1
    assert stats.failed == 1


def test_all_failed_sets_incomplete_data_status():
    """全部 LLM 失败 → status=incomplete_data（不伪装成 insufficient_candidates）。"""
    src = inspect.getsource(
        __import__(
            "app.services.local_site_crawler_service", fromlist=["XHSCrawler"]
        ).XHSCrawler._crawl_hybrid
    )
    assert "mg_all_failed" in src
    # 技术失败分支：显式 incomplete_data，且在"没有有效样本"分支**之前**
    assert 'if len(accepted) == 0 and mg_all_failed:' in src
    assert 'status.code = "incomplete_data"' in src
    # 语义说明必须在消息里体现"不代表笔记不相关"
    assert "不代表笔记不相关" in src


def test_budget_used_has_material_gate_key():
    """budget_used 有 v7 专属观测键，且与旧 deeprank_* 明确区分。"""
    src = inspect.getsource(
        __import__(
            "app.services.local_site_crawler_service", fromlist=["XHSCrawler"]
        ).XHSCrawler._build_response
    )
    assert 'budget_snap["material_gate"]' in src
    assert 'budget_snap["material_gate_semantics"]' in src
    assert "v7_single_dimension_relevance" in src


def test_items_contract_unchanged():
    """SearchCrawlResponse.items 契约未变。"""
    from app.models.schemas import NoteItem, SearchCrawlResponse

    resp = SearchCrawlResponse(
        target_count=20,
        count=0,
        used_keywords=[],
        items=[],
    )
    assert resp.items == []
    # NoteItem 字段未变
    fields = set(NoteItem.model_fields.keys())
    assert {
        "title", "content", "likes", "favorites", "comments",
        "author", "url", "content_type", "keyword_used",
    }.issubset(fields)
