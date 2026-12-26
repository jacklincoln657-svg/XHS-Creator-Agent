"""洞察语料入口：只读、不调模型、不跑采集。"""
from __future__ import annotations

import json

import pytest

from app.services.research.insight_corpus import (
    batch_indices,
    load_insight_corpus,
    parse_insight_corpus,
)


def _payload(notes):
    return {"run_id": "run_x", "params": {}, "notes": notes, "settlement": {}}


def _parse(payload, **kw):
    """解析测试语料；本文件默认**关闭准入门槛**（门槛本身另有专测）。"""
    kw.setdefault("min_comments", 0)
    return parse_insight_corpus(payload, **kw)


def _row(**kw):
    base = {
        "note_id": "n1",
        "url": "https://xhs/n1",
        "title": "t1",
        "source_keyword": "k1",
        "entry": "keep",
        "comments": ["a", "b"],
        "stop_reason": "no_more",
        "collected": 2,
    }
    base.update(kw)
    return base


def test_keeps_only_keep_entries_with_comments():
    corpus = _parse(
        _payload(
            [
                _row(),
                _row(note_id="dup", entry="duplicate", comments=["x"]),
                _row(note_id="vid", entry="video", comments=[]),
                _row(note_id="empty", comments=[]),
            ]
        )
    )
    assert [n.note_id for n in corpus.notes] == ["n1"]
    assert corpus.total_comments == 2


def test_excludes_noise_rows():
    """noise 篇的额度已被退回 ⇒ 不得再进入语料（否则与预算口径不一致）。"""
    corpus = _parse(
        _payload(
            [
                _row(note_id="kept1"),
                _row(note_id="noisy", stop_reason="noise", comments=["n1", "n2", "n3"]),
                _row(note_id="kept2"),
            ]
        )
    )
    assert [n.note_id for n in corpus.notes] == ["kept1", "kept2"]
    assert all(n.note_id != "noisy" for n in corpus.notes)


def test_does_not_dedupe_and_keeps_original_order():
    """⚠️ 入口层不去重：重复会改变覆盖分母、并使位置索引错位。"""
    corpus = _parse(
        _payload([_row(comments=["同一条", "其它", "同一条"])])
    )
    note = corpus.notes[0]
    assert note.comments == ["同一条", "其它", "同一条"]
    assert [i for i, _ in note.indexed()] == [0, 1, 2]
    groups = corpus.duplicate_groups()
    assert len(groups) == 1
    assert groups[0]["indices"] == [0, 2]


def test_skips_blank_text_only():
    corpus = _parse(_payload([_row(comments=["  ", "有效", ""])]))
    assert corpus.notes[0].comments == ["有效"]


def test_position_index_matches_original_array_position():
    """索引必须是 sidecar 原始数组位置（跳过空串后仍按原序压缩）。"""
    corpus = _parse(_payload([_row(comments=["a", "  ", "b", "c"])]))
    assert corpus.notes[0].indexed() == [(0, "a"), (1, "b"), (2, "c")]


def test_dict_comments_accepted():
    corpus = _parse(
        _payload([_row(comments=[{"content": "dict 形式"}, {"text": "text 字段"}])])
    )
    assert corpus.notes[0].comments == ["dict 形式", "text 字段"]


def test_excluded_count_recorded_but_not_analyzed():
    corpus = _parse(
        _payload([_row(comments=["a"], excluded=["噪声1", "噪声2"])])
    )
    note = corpus.notes[0]
    assert note.comments == ["a"]
    assert note.excluded_count == 2
    assert note.to_summary()["excluded"] == 2


def test_batch_indices_keep_global_position():
    corpus = _parse(_payload([_row(comments=[f"c{i}" for i in range(5)])]))
    batches = batch_indices(corpus.notes[0], 2)
    assert [len(b) for b in batches] == [2, 2, 1]
    flat = [idx for b in batches for idx, _ in b]
    assert flat == [0, 1, 2, 3, 4]
    assert batches[1][0] == (2, "c2")


def test_batch_indices_rejects_non_positive():
    corpus = _parse(_payload([_row()]))
    with pytest.raises(ValueError):
        batch_indices(corpus.notes[0], 0)


def test_load_missing_sidecar_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_insight_corpus("nope", runs_dir=tmp_path)


def test_load_reads_sidecar(tmp_path):
    d = tmp_path / "run_1"
    d.mkdir()
    (d / "insight_comments.json").write_text(
        json.dumps(_payload([_row()]), ensure_ascii=False), encoding="utf-8"
    )
    corpus = load_insight_corpus("run_1", runs_dir=tmp_path, min_comments=0)
    assert corpus.run_id == "run_x"
    assert corpus.total_comments == 2


def test_summary_counts():
    corpus = _parse(
        _payload([_row(comments=["a", "a", "b"]), _row(note_id="n2", comments=["c"])])
    )
    s = corpus.summary()
    assert s["notes"] == 2
    assert s["total_comments"] == 4
    assert s["duplicate_groups"] == 1
    assert s["duplicate_comments"] == 2


def test_summary_reports_body_chars():
    corpus = _parse(_payload([_row(body="正文字数")]))
    assert corpus.summary()["per_note"][0]["body_chars"] == 4


# ── 下游素材准入门槛（MIN_NOTE_COMMENTS）──────────────────────────────


def test_note_below_threshold_is_dropped_and_recorded():
    """29 条 < 30 ⇒ 整篇不进入下游，但必须被**记录**（不静默丢弃）。"""
    corpus = parse_insight_corpus(
        _payload([_row(note_id="small", comments=[f"c{i}" for i in range(29)])])
    )
    assert corpus.notes == []
    assert [(d["note_id"], d["comments"]) for d in corpus.dropped] == [("small", 29)]
    s = corpus.summary()
    assert s["dropped_notes"] == 1
    assert s["dropped_comments"] == 29
    assert s["notes"] == 0


def test_note_at_threshold_is_kept():
    """30 条 ⇒ 恰好达到门槛，保留。"""
    corpus = parse_insight_corpus(
        _payload([_row(note_id="ok", comments=[f"c{i}" for i in range(30)])])
    )
    assert [n.note_id for n in corpus.notes] == ["ok"]
    assert corpus.dropped == []
    assert corpus.summary()["dropped_notes"] == 0


def test_threshold_zero_disables_filter():
    corpus = parse_insight_corpus(
        _payload([_row(note_id="tiny", comments=["a"])]), min_comments=0
    )
    assert [n.note_id for n in corpus.notes] == ["tiny"]
    assert corpus.dropped == []


def test_threshold_does_not_look_at_stop_reason():
    """⚠️ 素材门槛只看条数：额度不足但条数够的篇仍然保留。"""
    corpus = parse_insight_corpus(
        _payload(
            [
                _row(
                    note_id="capped",
                    stop_reason="global_cap",
                    comments=[f"c{i}" for i in range(40)],
                )
            ]
        )
    )
    assert [n.note_id for n in corpus.notes] == ["capped"]


# ── 统一素材入口 → A 层材料（A/B 同一份语料）────────────────────────


def _write_sidecar(tmp_path, notes):
    d = tmp_path / "run_1"
    d.mkdir(exist_ok=True)
    (d / "insight_comments.json").write_text(
        json.dumps(_payload(notes), ensure_ascii=False), encoding="utf-8"
    )


def _patch_runs_dir(monkeypatch, tmp_path):
    """隔离 run 目录，并**关闭准入门槛**（本文件的假语料都很小）。"""
    from app.services.research import insight_corpus, run_store

    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(insight_corpus, "MIN_NOTE_COMMENTS", 0)


def test_materials_come_from_corpus_without_bundles(monkeypatch, tmp_path):
    """⭐ A 层素材来自语料，不依赖 bundle 是否存在。"""
    from app.services.research.insight_research_service import (
        _load_insight_materials,
    )

    _write_sidecar(tmp_path, [_row(comments=["a", "b"], body="正文")])
    _patch_runs_dir(monkeypatch, tmp_path)

    works, singles, failed = _load_insight_materials("run_1")
    assert len(works) == 1
    w = works[0]
    assert w.note_id == "n1"
    assert w.content == "正文"
    assert w.body_status == "success"
    assert [c.text for c in w.comments] == ["a", "b"]
    assert w.comments_status == "success"
    assert w.author is None  # 语料无作者 ⇒ 不推断
    assert singles == []  # 快照依赖 bundle ⇒ 如实留空
    assert failed == []


def test_materials_keep_comments_when_body_empty(monkeypatch, tmp_path):
    """⭐ 正文为空 ⇒ 不排除该篇，评论仍然是有效素材。"""
    from app.services.research.insight_research_service import (
        _load_insight_materials,
    )

    _write_sidecar(tmp_path, [_row(comments=["a"])])
    _patch_runs_dir(monkeypatch, tmp_path)

    works, _singles, _failed = _load_insight_materials("run_1")
    assert len(works) == 1
    assert works[0].content == ""
    assert works[0].body_status == "failed"
    assert [c.text for c in works[0].comments] == ["a"]


def test_materials_skip_noise_rows(monkeypatch, tmp_path):
    """noise 行不是分析素材（与 B 层同一判定：统一入口已过滤）。"""
    from app.services.research.insight_research_service import (
        _load_insight_materials,
    )

    _write_sidecar(
        tmp_path,
        [
            _row(note_id="n1", comments=["a"]),
            _row(note_id="n2", comments=["x"], stop_reason="noise"),
        ],
    )
    _patch_runs_dir(monkeypatch, tmp_path)

    works, _singles, _failed = _load_insight_materials("run_1")
    assert [w.note_id for w in works] == ["n1"]


def test_materials_missing_sidecar_is_empty(monkeypatch, tmp_path):
    from app.services.research.insight_research_service import (
        _load_insight_materials,
    )

    _patch_runs_dir(monkeypatch, tmp_path)
    assert _load_insight_materials("nope") == ([], [], [])


def test_corpus_note_ids_reflect_actual_material(monkeypatch, tmp_path):
    """⭐ 指纹用实际语料 note_id，不是 recall 候选全集。"""
    from app.services.research.insight_research_service import _corpus_note_ids

    _write_sidecar(
        tmp_path,
        [_row(note_id="n1", comments=["a"]), _row(note_id="n2", comments=[])],
    )
    _patch_runs_dir(monkeypatch, tmp_path)
    assert _corpus_note_ids("run_1") == ["n1"]
    assert _corpus_note_ids("nope") == []
