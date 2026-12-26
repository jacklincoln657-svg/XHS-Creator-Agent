"""评论旁路分析：本地可测部分（不依赖 LLM）。"""

from app.services.comment.comment_analyzer import _normalize_comments, _empty_snapshot


def test_normalize_sorts_by_likes_and_caps():
    comments = [
        {"text": "低赞", "likes": 1},
        {"text": "高赞干货：别硬选不适合的T0", "likes": 99},
        {"text": "中赞", "likes": 10},
    ]
    texts = _normalize_comments(comments, max_comments=2)
    assert texts[0].startswith("高赞")
    assert len(texts) == 2


def test_empty_list_snapshot():
    snap = _empty_snapshot("无有效信息（评论列表为空）")
    assert "无有效信息" in snap.discussion_topic
    assert snap.audience_dislikes.startswith("无有效信息")
    assert "建议" not in snap.sentiment_trend
    assert snap.golden_quotes == []
