"""预期创作者导出字段适配层（可调整，非已验证官方格式）。

mapping_profile = expected_creator_export_v1
CSV 以表现指标为主；正文/评论不由此导入。
拿到真实 CSV 后只改本文件别名表，不必推翻导入主流程。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

MAPPING_PROFILE = "expected_creator_export_v1"

# 逻辑字段 → 可识别的表头别名（小写、去空白后匹配）
COLUMN_ALIASES: Dict[str, List[str]] = {
    "note_id": [
        "note_id",
        "noteid",
        "笔记id",
        "作品id",
        "内容id",
        "内容id",
        "id",
    ],
    "title": ["title", "标题", "笔记标题", "作品标题"],
    "published_at": [
        "published_at",
        "publish_time",
        "发布时间",
        "首次发布时间",
        "date",
    ],
    # 仅作匹配辅助；若 CSV 误带正文列，汇合时忽略，不覆盖 Dataset 正文
    "content": ["content", "body", "正文", "笔记正文"],
    "public_url": ["public_url", "url", "链接", "笔记链接", "作品链接"],
    "impressions": ["impressions", "曝光", "曝光量", "曝光数"],
    "reads": ["reads", "views", "阅读", "阅读量", "观看", "观看量"],
    "likes": ["likes", "点赞", "点赞数", "赞"],
    "collects": ["collects", "收藏", "收藏数"],
    "comments_count": ["comments_count", "comments", "评论", "评论数"],
    "shares": ["shares", "分享", "分享数", "转发"],
    "follower_delta": ["follower_delta", "涨粉", "涨粉数", "净增粉丝"],
    "avg_watch_duration": [
        "avg_watch_duration",
        "人均观看时长",
        "平均观看时长",
        "观看时长",
    ],
    "cover_ctr": ["cover_ctr", "封面点击率", "点击率"],
    "danmaku": ["danmaku", "弹幕", "弹幕数"],
    "content_type": ["content_type", "体裁", "笔记类型", "内容类型"],
    "stat_window": ["stat_window", "统计周期", "统计窗口", "时间范围"],
    "data_origin": ["data_origin", "数据来源标记", "origin"],
}

# 会写入 SourcedMetric 的逻辑字段（指标）
METRIC_FIELDS = (
    "impressions",
    "reads",
    "likes",
    "collects",
    "comments_count",
    "shares",
    "follower_delta",
    "avg_watch_duration",
    "cover_ctr",
    "danmaku",
)

# 变化率类字段：允许负值
CHANGE_RATE_FIELDS = ("change_rate",)

# 身份/匹配辅助（非正文内容）
IDENTITY_FIELDS = (
    "note_id",
    "public_url",
    "title",
    "published_at",
)

# 作品属性（匹配后可写入 work，不属于指标）
WORK_ATTRIBUTE_FIELDS = ("content_type",)

# 至少需要其一才能尝试匹配；否则行级错误
IDENTITY_ANY_OF = ("note_id", "public_url", "title", "published_at")


def has_identity(mapping: Dict[str, Optional[str]]) -> bool:
    """至少一列可用于作品识别（含发布时间：真实导出常见标题为空）。"""
    return any(mapping.get(k) for k in IDENTITY_ANY_OF)

META_FIELDS = ("stat_window", "data_origin")

# content 若出现在 CSV 中仅忽略，不参与写入
IGNORED_WRITE_FIELDS = ("content",)


def normalize_header(h: str) -> str:
    return "".join(str(h or "").strip().lower().split())


def build_header_index(headers: List[str]) -> Dict[str, int]:
    """规范化表头 → 列下标（后者覆盖前者）。"""
    out: Dict[str, int] = {}
    for i, h in enumerate(headers):
        key = normalize_header(h)
        if key:
            out[key] = i
    return out


def suggest_mapping(headers: List[str]) -> Dict[str, Optional[str]]:
    """逻辑字段 → 原始表头名（未识别则为 None）。"""
    index = build_header_index(headers)
    raw_by_norm: Dict[str, str] = {}
    for h in headers:
        n = normalize_header(h)
        if n and n not in raw_by_norm:
            raw_by_norm[n] = h

    mapping: Dict[str, Optional[str]] = {}
    used_norms = set()
    for logical, aliases in COLUMN_ALIASES.items():
        found: Optional[str] = None
        for alias in aliases:
            an = normalize_header(alias)
            if an in index and an not in used_norms:
                found = raw_by_norm.get(an, headers[index[an]])
                used_norms.add(an)
                break
        mapping[logical] = found
    return mapping


def apply_user_mapping(
    suggested: Dict[str, Optional[str]],
    overrides: Optional[Dict[str, Optional[str]]],
) -> Dict[str, Optional[str]]:
    out = dict(suggested)
    if not overrides:
        return out
    for k, v in overrides.items():
        if k in COLUMN_ALIASES:
            out[k] = v if v else None
    return out


def mapping_coverage(
    mapping: Dict[str, Optional[str]],
) -> Tuple[List[str], List[str], List[str]]:
    """返回 (已映射, 身份缺失提示, 未映射可选指标)。"""
    mapped = [k for k, v in mapping.items() if v]
    has_identity_col = has_identity(mapping)
    missing_req = [] if has_identity_col else ["identity(note_id|public_url|title|published_at)"]
    unmapped_opt = [k for k in METRIC_FIELDS if not mapping.get(k)]
    return mapped, missing_req, unmapped_opt
