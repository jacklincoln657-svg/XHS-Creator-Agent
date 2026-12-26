"""NoteBundle 落盘：本地可测（不依赖 LLM / 网络）。"""

from pathlib import Path

from app.services.note_bundle_store import (
    extract_note_id,
    merge_comments,
    sanitize_raw_content,
    upsert_from_fetch,
    write_comment_snapshot,
    load_bundle,
)
from app.models.schemas import CommentAnalysisSnapshot


def test_sanitize_strips_html():
    raw = "<p>打野<strong>节奏</strong></p>&nbsp;第一"
    out = sanitize_raw_content(raw)
    assert "<" not in out
    assert "打野节奏" in out
    assert "第一" in out


def test_extract_note_id_from_explore_url():
    url = "https://www.xiaohongshu.com/explore/64abc123def4567890abcdef?xsec_token=xx"
    assert extract_note_id(url) == "64abc123def4567890abcdef"


def test_upsert_and_snapshot_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )
    b = upsert_from_fetch(
        url="https://www.xiaohongshu.com/explore/aabbccddeeff001122334455",
        title="测试标题",
        raw_content="<p>正文干货一二三</p>",
        likes=10,
        collects=2,
        comments_count=5,
        comments=[
            {"text": "高赞评论", "likes": 99},
            {"text": "低赞", "likes": 1},
        ],
        max_comments=50,
    )
    assert b.note_id == "aabbccddeeff001122334455"
    assert b.raw_content == "正文干货一二三"
    assert b.comments_raw[0] == "高赞评论"
    assert b.comment_snapshot is None

    snap = CommentAnalysisSnapshot(
        discussion_topic="测",
        consensus="无有效信息",
        controversy="无有效信息",
        audience_dislikes="无有效信息",
        core_viewpoints=["无有效信息"],
        sentiment_trend="友好探讨",
        golden_quotes=[],
    )
    write_comment_snapshot(b.note_id, snap)
    loaded = load_bundle(b.note_id)
    assert loaded is not None
    assert loaded.comment_snapshot is not None
    assert loaded.comment_snapshot.discussion_topic == "测"
    assert "建议" not in loaded.comment_snapshot.sentiment_trend


def test_storage_respects_caller_max_comments(tmp_path, monkeypatch):
    """⚠️ 回归：存储层**尊重调用方**的 max_comments，不再写死 50。

    历史缺陷：`merge_comments` / `_normalize_comment_texts` 曾写死
    `min(int(max_comments), 50)`，把上游 `hybrid_comment_fetcher` 明确
    传入的 `limit_per_note`（= 100）静默砍成 50 —— 实测单次采集
    丢 752 条评论。
    """
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )
    nid = "aabbccddeeff001122334455"
    comments = [{"text": "评论%03d" % i, "likes": 0} for i in range(120)]

    # 1) upsert_from_fetch：传 120 ⇒ 存 120（不再被砍到 50）
    b = upsert_from_fetch(
        url="https://www.xiaohongshu.com/explore/" + nid,
        title="标题",
        raw_content="正文",
        comments=comments,
        max_comments=120,
    )
    assert len(b.comments_raw) == 120

    # 2) merge_comments：传 100 ⇒ 存 100（上游 limit_per_note 的默认值）
    merged = merge_comments(
        nid,
        [{"text": "新增评论%03d" % i, "likes": 0} for i in range(100)],
        max_comments=100,
    )
    assert merged is not None
    assert len(merged.comments_raw) == 100

    # 3) 小上限仍生效（截断语义未变）
    merged2 = merge_comments(
        nid,
        [{"text": "再来一条", "likes": 0}],
        max_comments=30,
    )
    assert merged2 is not None
    assert len(merged2.comments_raw) == 30
