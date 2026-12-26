"""自有账号评论资料汇总（M3）单元测试。

覆盖要点
--------
1. 作者本人评论必须被排除在读者反馈之外（否则污染受众画像）
2. 评论编号稳定且可回溯
3. 长文本截断
4. 已知限制继承自 dataset
5. max_works 截断时显式注明未纳入篇数
6. 落盘 / 回读往返一致
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.own_account_audience_digest import (
    DEFAULT_TEXT_LIMIT,
    AudienceDigest,
    DigestComment,
    DigestWork,
    _derive_account_name,
    build_digest,
    digest_paths,
    load_digest,
    save_digest,
)


# ---------------------------------------------------------------- fixtures


class _Comment:
    def __init__(
        self,
        text: str,
        author_id: str = "reader_001",
        author: str = "某读者",
        likes=None,
        is_reply: bool = False,
        attribution_ok: bool = True,
    ):
        self.text = text
        self.author_id = author_id
        self.author = author
        self.likes = likes
        self.is_reply = is_reply
        self.attribution_ok = attribution_ok


class _Work:
    def __init__(self, note_id, title, author="谈亦默", comments=None):
        self.note_id = note_id
        self.title = title
        self.author = author
        self.comments = comments or []
        self.public_url = f"https://www.xiaohongshu.com/user/profile/abc/{note_id}"


class _Dataset:
    def __init__(self, works, dataset_id="ds_test", role="external_public", known_limits=None):
        self.dataset_id = dataset_id
        self.account_role = role
        self.account_user_id = "acct_001"
        self.display_label = "测试账号"
        self.homepage_url = "https://www.xiaohongshu.com/user/profile/abc"
        self.works = works
        self.known_limits = known_limits or ["原始限制 A"]


# ---------------------------------------------------------------- 测试


def test_author_comment_excluded_from_reader_feedback():
    """作者本人评论必须被排除，否则 LLM 会把作者的话当读者反馈。"""
    works = [
        _Work(
            "n1",
            "作品一",
            comments=[
                _Comment("你心中完美的短篇是哪些？", author_id="acct_001", author="谈亦默"),
                _Comment("边城读着很难受", author_id="reader_1", author="读者甲"),
                _Comment("这本书好到可以容忍很烂的翻译", author_id="acct_001", author="谈亦默"),
                _Comment("推荐非虚构", author_id="reader_2", author="读者乙"),
            ],
        )
    ]
    d = build_digest(_Dataset(works))

    assert d.author_comment_count == 2
    assert d.reader_comment_count == 2
    assert d.total_comments == 4  # total_comments 含作者本人

    texts = [c.text for w in d.works for c in w.comments]
    assert "你心中完美的短篇是哪些？" not in texts
    assert "这本书好到可以容忍很烂的翻译" not in texts
    assert "边城读着很难受" in texts
    assert "推荐非虚构" in texts


def test_author_comment_detected_by_name_fallback():
    """没有 author_id 时，按作者名兜底识别。"""
    works = [
        _Work(
            "n1",
            "作品一",
            comments=[
                _Comment("作者引导语", author_id="", author="谈亦默"),
                _Comment("读者留言", author_id="reader_1", author="读者甲"),
            ],
        )
    ]
    d = build_digest(_Dataset(works))
    assert d.author_comment_count == 1
    assert d.reader_comment_count == 1


def test_author_prompts_recorded_separately():
    """作者引导语单独留存，供理解作者如何引导互动。"""
    works = [
        _Work(
            "n1",
            "作品一",
            comments=[
                _Comment("作者引导语", author_id="acct_001", author="谈亦默"),
                _Comment("读者留言", author_id="reader_1", author="读者甲"),
            ],
        )
    ]
    d = build_digest(_Dataset(works))
    assert len(d.author_prompts) == 1
    p = d.author_prompts[0]
    assert p["work_ref"] == "W1"
    assert "作者引导语" in p["text"]


def test_comment_ref_is_stable_and_traceable():
    """评论编号必须稳定、可回溯到具体作品与序号。"""
    works = [
        _Work("n1", "作品一", comments=[_Comment(f"评论{i}") for i in range(3)]),
        _Work("n2", "作品二", comments=[_Comment(f"评论{i}") for i in range(2)]),
    ]
    d = build_digest(_Dataset(works))

    refs = [c.ref for w in d.works for c in w.comments]
    assert refs == ["W1-1", "W1-2", "W1-3", "W2-1", "W2-2"]

    # 每个编号能定位到唯一作品
    for w in d.works:
        for c in w.comments:
            assert c.ref.startswith(w.ref_prefix + "-")


def test_text_truncated_at_limit():
    """超长评论按 text_limit 截断，并标记 truncated。"""
    long_text = "字" * 500
    works = [_Work("n1", "作品一", comments=[_Comment(long_text)])]
    d = build_digest(_Dataset(works), text_limit=50)

    c = d.works[0].comments[0]
    assert len(c.text) == 50
    assert c.truncated is True


def test_short_text_not_marked_truncated():
    works = [_Work("n1", "作品一", comments=[_Comment("短评论")])]
    d = build_digest(_Dataset(works), text_limit=200)
    assert d.works[0].comments[0].truncated is False


def test_blank_comment_skipped():
    """空评论不应占用编号。"""
    works = [
        _Work(
            "n1",
            "作品一",
            comments=[_Comment("   "), _Comment("有效评论")],
        )
    ]
    d = build_digest(_Dataset(works))
    assert len(d.works[0].comments) == 1
    assert d.works[0].comments[0].ref == "W1-1"


def test_account_name_derived_from_work_author():
    """账号显示名应取自 works[].author，而非角色化的 display_label。"""
    works = [_Work("n1", "作品一", author="谈亦默"), _Work("n2", "作品二", author="谈亦默")]
    ds = _Dataset(works)
    ds.display_label = "外部测试语料"  # 角色标签，不是账号名
    d = build_digest(ds)
    assert d.account_label == "谈亦默"


def test_account_name_falls_back_to_display_label():
    """推不出账号名时回落到 display_label。"""
    works = [_Work("n1", "作品一", author="")]
    ds = _Dataset(works)
    ds.display_label = "自有账号语料"
    d = build_digest(ds)
    assert d.account_label == "自有账号语料"


def test_explicit_account_name_wins():
    works = [_Work("n1", "作品一", author="谈亦默")]
    ds = _Dataset(works)
    d = build_digest(ds, account_name="指定名")
    assert d.account_label == "指定名"


def test_known_limits_inherited():
    works = [_Work("n1", "作品一", comments=[_Comment("x")])]
    d = build_digest(_Dataset(works, known_limits=["原始限制 A", "原始限制 B"]))
    assert "原始限制 A" in d.known_limits
    assert "原始限制 B" in d.known_limits


def test_max_works_records_excluded_count():
    """截断时必须显式注明未纳入篇数，不静默丢弃。"""
    works = [_Work(f"n{i}", f"作品{i}", comments=[_Comment("x")]) for i in range(5)]
    d = build_digest(_Dataset(works), max_works=3)

    assert len(d.works) == 3
    assert any("另有 2 篇未纳入" in lim for lim in d.known_limits)


def test_no_max_works_no_exclusion_note():
    works = [_Work(f"n{i}", f"作品{i}", comments=[_Comment("x")]) for i in range(3)]
    d = build_digest(_Dataset(works))
    assert not any("未纳入" in lim for lim in d.known_limits)


def test_markdown_contains_required_sections():
    """Markdown 必须包含关键小节，供 LLM 稳定定位。"""
    works = [
        _Work(
            "n1",
            "作品一",
            comments=[
                _Comment("作者引导", author_id="acct_001", author="谈亦默"),
                _Comment("读者留言", likes=3),
            ],
        )
    ]
    d = build_digest(_Dataset(works), source_note="测试数据说明")
    md = d.to_markdown()

    assert "# 自有账号评论资料汇总" in md
    assert "## 覆盖情况" in md
    assert "## 作品清单" in md
    assert "## 逐篇详情" in md
    assert "读者评论（纳入分析）：1" in md
    assert "账号本人的置顶引导语" in md
    assert "测试数据说明" in md
    assert "[W1-1]" in md


def test_json_excludes_full_long_text():
    """JSON 只存截断后文本，不落完整长评论。"""
    long_text = "字" * 500
    works = [_Work("n1", "作品一", comments=[_Comment(long_text)])]
    d = build_digest(_Dataset(works), text_limit=50)
    payload = json.dumps(d.to_dict(), ensure_ascii=False)

    assert "字" * 500 not in payload
    assert "字" * 50 in payload


def test_stats_block_consistent():
    works = [
        _Work(
            "n1",
            "作品一",
            comments=[
                _Comment("作者", author_id="acct_001", author="谈亦默"),
                _Comment("读者甲"),
                _Comment("读者乙"),
            ],
        ),
        _Work("n2", "作品二", comments=[]),
    ]
    d = build_digest(_Dataset(works))
    st = d.to_dict()["stats"]

    assert st["works_total"] == 2
    assert st["works_with_comments"] == 1
    assert st["works_without_comments"] == 1
    assert st["comments_total"] == 3
    assert st["author_comments_excluded"] == 1
    assert st["comments_included"] == 2


def test_save_and_load_roundtrip(tmp_path, monkeypatch):
    """落盘 → 回读，数据应完全一致。"""
    import app.services.own_account_audience_digest as mod

    monkeypatch.setattr(mod, "DIGEST_DIR", tmp_path / "audience_digest")

    works = [
        _Work(
            "n1",
            "作品一",
            comments=[
                _Comment("作者引导", author_id="acct_001", author="谈亦默"),
                _Comment("读者留言", likes=7),
            ],
        )
    ]
    d = build_digest(_Dataset(works, dataset_id="ds_rt"), source_note="往返测试")
    md_path, json_path = save_digest(d)

    assert md_path.exists() and json_path.exists()

    loaded = load_digest("ds_rt")
    assert loaded is not None
    assert loaded.dataset_id == "ds_rt"
    assert loaded.reader_comment_count == 1
    assert loaded.author_comment_count == 1
    assert loaded.source_note == "往返测试"
    assert loaded.works[0].comments[0].ref == "W1-1"
    assert loaded.works[0].comments[0].likes == 7


def test_load_digest_missing_returns_none(tmp_path, monkeypatch):
    import app.services.own_account_audience_digest as mod

    monkeypatch.setattr(mod, "DIGEST_DIR", tmp_path / "none")
    assert load_digest("ds_not_exist") is None


def test_snapshot_attach_and_status():
    """M2 的单篇观察可挂进汇总文件。"""
    works = [_Work("n1", "作品一", comments=[_Comment("读者留言")])]
    d = build_digest(
        _Dataset(works),
        snapshots={"n1": {"discussion_topic": "讨论焦点", "consensus": "基本共识"}},
        snapshot_status={"n1": "present"},
    )
    assert d.works_with_snapshot == 1
    assert d.works[0].snapshot["discussion_topic"] == "讨论焦点"

    md = d.to_markdown()
    assert "#### 单篇观察" in md
    assert "讨论焦点" in md


def test_snapshot_failed_marked():
    works = [_Work("n1", "作品一", comments=[_Comment("读者留言")])]
    d = build_digest(_Dataset(works), snapshot_status={"n1": "failed"})
    assert d.works_with_snapshot == 0
    assert d.works[0].snapshot_status == "failed"
    assert "本篇单篇分析失败" in d.to_markdown()


# ---------------------------------------------------------------- 账号名回落


def test_derive_account_name_from_works_author():
    """账号名优先从作品作者名推导（display_label 可能是角色标签）。"""

    class _W:
        def __init__(self, a):
            self.author = a

    assert _derive_account_name([_W("逝水"), _W("逝水")]) == "逝水"
    # 多个不同作者 → 不猜
    assert _derive_account_name([_W("甲"), _W("乙")]) == ""
    assert _derive_account_name([]) == ""


def test_account_label_prefers_works_author_over_display_label():
    """works[].author 优先于 dataset.display_label。"""
    works = [_Work("n1", "作品一", author="逝水", comments=[_Comment("读者留言")])]
    ds = _Dataset(works)
    ds.display_label = "外部测试语料"

    d = build_digest(ds, snapshot_status={})
    assert d.account_label == "逝水"


def test_account_label_falls_back_to_display_label():
    """作品没作者名时，用 display_label。"""
    works = [_Work("n1", "作品一", comments=[_Comment("读者留言")])]
    ds = _Dataset(works)
    ds.display_label = "谈亦默"

    d = build_digest(ds, snapshot_status={})
    assert d.account_label == "谈亦默"
