from collections import Counter
from typing import List
import re

import jieba

from app.models.schemas import (
    NoteItem,
    ScoredNoteItem,
    AnalyzeResponse,
    TitleFeatureStats,
)


STOPWORDS = {
    "的", "了", "和", "是", "我", "也", "很", "都", "就", "又", "太",
    "在", "真的", "一个", "这", "几款", "适合", "怎么", "到底", "一下",
    "以及", "我们", "你们", "他们", "自己", "可以", "不会", "就是"
}

RECOMMENDATION_WORDS = [
    "推荐", "合集", "测评", "避雷", "平替", "必备", "清单", "教程", "分享"
]


def calculate_viral_score(note: NoteItem) -> float:
    """
    Calculate a simple viral score based on engagement.
    """
    return note.likes * 0.4 + note.favorites * 0.4 + note.comments * 0.2


def extract_title_keywords(notes: List[NoteItem], top_k: int = 10) -> List[str]:
    """
    Extract keywords from Chinese titles using jieba.
    """
    all_words = []

    for note in notes:
        words = jieba.lcut(note.title)
        for word in words:
            cleaned = word.strip()
            if (
                cleaned
                and cleaned not in STOPWORDS
                and len(cleaned) >= 2
                and not re.fullmatch(r"[\W_]+", cleaned)
            ):
                all_words.append(cleaned)

    counter = Counter(all_words)
    return [word for word, _ in counter.most_common(top_k)]


def extract_top_tags(notes: List[NoteItem], top_k: int = 10) -> List[str]:
    """
    Extract top tags from all notes.
    """
    all_tags = []
    for note in notes:
        all_tags.extend(note.tags)

    counter = Counter(all_tags)
    return [tag for tag, _ in counter.most_common(top_k)]


def analyze_title_features(notes: List[NoteItem]) -> TitleFeatureStats:
    """
    Analyze title-level statistical features.
    """
    total_titles = len(notes)
    if total_titles == 0:
        return TitleFeatureStats(
            average_title_length=0,
            titles_with_numbers=0,
            titles_with_recommendation_words=0,
            titles_with_question_marks=0,
        )

    total_length = 0
    titles_with_numbers = 0
    titles_with_recommendation_words = 0
    titles_with_question_marks = 0

    for note in notes:
        title = note.title
        total_length += len(title)

        if re.search(r"\d", title):
            titles_with_numbers += 1

        if any(word in title for word in RECOMMENDATION_WORDS):
            titles_with_recommendation_words += 1

        if "?" in title or "？" in title:
            titles_with_question_marks += 1

    return TitleFeatureStats(
        average_title_length=round(total_length / total_titles, 2),
        titles_with_numbers=titles_with_numbers,
        titles_with_recommendation_words=titles_with_recommendation_words,
        titles_with_question_marks=titles_with_question_marks,
    )


def extract_title_patterns(notes: List[NoteItem], top_k: int = 10) -> List[str]:
    """
    Extract frequent pattern words appearing in titles.
    """
    pattern_counter = Counter()

    for note in notes:
        title = note.title
        for word in RECOMMENDATION_WORDS:
            if word in title:
                pattern_counter[word] += 1

    return [word for word, _ in pattern_counter.most_common(top_k)]


def generate_insight_points(
    notes: List[NoteItem],
    top_keywords: List[str],
    top_tags: List[str],
    title_stats: TitleFeatureStats,
    title_patterns: List[str],
) -> List[str]:
    """
    生成**样本内观察统计**。

    边界（与 `content_generation_prompt.txt` / 模块职责划分一致）：
    - 只陈述「本次样本中出现了什么」，不推断「哪种表达更受欢迎 / 更容易被点击 /
      更可能爆 / 质量更高」。
    - 互动量（likes/favorites/comments）**只作观察，不作质量结论**；
      不把 `viral_score` 当作内容质量基线。
    - 样本结论不等于领域结论：措辞一律限定在「本次样本中」。
    """
    insights = []

    if top_tags:
        insights.append(
            f"本次样本中高频出现的标签有：{', '.join(top_tags[:3])}（仅样本内出现情况）"
        )

    if top_keywords:
        insights.append(
            f"本次样本标题中的高频关键词包括：{', '.join(top_keywords[:5])}"
            "（仅样本内出现统计，不含效果判断）"
        )

    if title_patterns:
        insights.append(
            f"本次样本标题中出现的模式词有：{', '.join(title_patterns[:5])}"
            "（仅样本内出现统计，不含偏好度判断）"
        )

    if title_stats.titles_with_numbers > 0:
        insights.append(
            f"本次样本中有 {title_stats.titles_with_numbers} 条标题包含数字"
            "（仅计数，不作形式效果判断）"
        )

    if title_stats.titles_with_question_marks > 0:
        insights.append(
            f"本次样本中有 {title_stats.titles_with_question_marks} 条标题使用问句"
            "（仅计数，不作形式效果判断）"
        )

    return insights


def analyze_notes(notes: List[NoteItem], top_n: int = 3) -> AnalyzeResponse:
    """
    Analyze notes and return a richer content-insight report.

    `viral_score` 的职责边界（已核定）：
    - **仅用于 `top_notes` 的内部排序**（哪几条先展示），不作为内容质量结论。
    - **不影响进入机会分析 / Writer 材料的样本集合**：机会分析走
      `direct_insights_service.items_to_note_items`（按采集 run 原序切片），
      Writer 材料排序走 `writing_ammo.rank_notes_for_ammo`（主题/受众相关度），
      两者都不经过本函数的排序。
    - 因此 `viral_score` 的计算与排序逻辑保持不变，**只剥离其质量表述**。
    """
    scored_notes = [
        ScoredNoteItem(**note.model_dump(), viral_score=calculate_viral_score(note))
        for note in notes
    ]

    scored_notes.sort(key=lambda x: x.viral_score, reverse=True)

    top_notes = scored_notes[:top_n]
    top_keywords = extract_title_keywords(notes)
    top_tags = extract_top_tags(notes)
    title_stats = analyze_title_features(notes)
    title_patterns = extract_title_patterns(notes)
    insight_points = generate_insight_points(
        notes=notes,
        top_keywords=top_keywords,
        top_tags=top_tags,
        title_stats=title_stats,
        title_patterns=title_patterns,
    )

    summary = (
        f"共分析 {len(notes)} 条内容。本次样本的话题集中在 "
        f"{'、'.join(top_tags[:3]) if top_tags else '若干话题'}，"
        + (
            f"标题中出现的模式词有“{'、'.join(title_patterns[:3])}”，"
            if title_patterns
            else ""
        )
        + "整体上偏向实用建议、经验分享和问题解决型内容。"
        "以上仅为本次样本内的出现统计，不含效果与质量判断。"
    )

    return AnalyzeResponse(
        total_count=len(notes),
        top_notes=top_notes,
        top_keywords=top_keywords,
        top_tags=top_tags,
        title_feature_stats=title_stats,
        title_patterns=title_patterns,
        insight_points=insight_points,
        summary=summary,
    )