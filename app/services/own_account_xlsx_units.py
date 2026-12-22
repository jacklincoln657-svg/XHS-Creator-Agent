"""小红书创作者后台导出单位与语义归一（基于真实 XLSX 样本确认）。

真实样本观察（2026-10-30，只读检查）：
- 笔记列表明细表：曝光/观看量/封面点击率(0.191 比例)/点赞/评论/收藏/涨粉/分享/
  人均观看时长(秒)/弹幕；无 note_id、无 URL；表头前有合并横幅行。
- 近7日观看数据：封面点击率(%) 31.1；平均观看时长(s) 14.4；趋势页封面点击率 "28%"、
  平均观看时长 "16秒"（字符串带单位）。
- 近7日互动/涨粉数据：环比可正可负（取消关注环比 -100%）。
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

# 逻辑指标名 → 规范单位
UNIT_RATIO = "ratio"  # 0-1 比例
UNIT_PERCENT = "percent"  # 百分数数值（31.1 表示 31.1%）
UNIT_COUNT = "count"
UNIT_SECONDS = "seconds"
UNIT_UNKNOWN = "unknown"

# 展示单位（用于账号级周期数据）
_DISPLAY_UNITS = {
    UNIT_RATIO: "%",
    UNIT_PERCENT: "%",
    UNIT_COUNT: "",
    UNIT_SECONDS: "s",
    UNIT_UNKNOWN: "",
}


def display_unit(unit: str) -> str:
    return _DISPLAY_UNITS.get(unit, "")


_PCT_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s*%$")
_SEC_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s*(?:秒|s|sec|min|分)?$", re.IGNORECASE)
_MS_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s*ms$", re.IGNORECASE)


def parse_ratio_like(raw: object) -> Tuple[Optional[float], str]:
    """把 '0.191' / '31.1' / '28%' 统一成比例(0-1)，返回 (value, unit)。

    判定规则：
    - 带 % 的字符串 → 数值/100
    - 裸小数且 <=1 → 原值视为比例
    - 裸数值 >1 → 视为百分数，/100
    """
    if raw is None:
        return None, UNIT_UNKNOWN
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        v = float(raw)
        if v <= 1:
            return v, UNIT_RATIO
        return v / 100.0, UNIT_RATIO
    text = str(raw).strip()
    if not text:
        return None, UNIT_UNKNOWN
    m = _PCT_RE.match(text)
    if m:
        return float(m.group(1)) / 100.0, UNIT_RATIO
    try:
        v = float(text)
    except ValueError:
        return None, UNIT_UNKNOWN
    if v <= 1:
        return v, UNIT_RATIO
    return v / 100.0, UNIT_RATIO


def parse_seconds(raw: object) -> Tuple[Optional[float], str]:
    """把 '16秒' / '14.4' / 29 统一成秒。"""
    if raw is None:
        return None, UNIT_UNKNOWN
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw), UNIT_SECONDS
    text = str(raw).strip()
    if not text:
        return None, UNIT_UNKNOWN
    m = _MS_RE.match(text)
    if m:
        return float(m.group(1)) / 1000.0, UNIT_SECONDS
    m = _SEC_RE.match(text)
    if m:
        v = float(m.group(1))
        if text.lower().endswith("ms"):
            v = v / 1000.0
        if text.endswith("分") or text.lower().endswith("min"):
            v = v * 60.0
        return v, UNIT_SECONDS
    return None, UNIT_UNKNOWN


def parse_count(raw: object) -> Tuple[Optional[float], str]:
    """计数类：整数/浮点；空与占位符 → None。"""
    if raw is None:
        return None, UNIT_COUNT
    if isinstance(raw, bool):
        return None, UNIT_COUNT
    if isinstance(raw, (int, float)):
        return float(raw), UNIT_COUNT
    text = str(raw).strip().replace(",", "")
    if not text or text in ("-", "—", "暂无", "暂不可用", "null", "None", "N/A"):
        return None, UNIT_COUNT
    try:
        return float(text), UNIT_COUNT
    except ValueError:
        return None, UNIT_COUNT


def parse_ratio_percent_change(raw: object) -> Tuple[Optional[float], str]:
    """环比（%）：允许负值；'31.1' → 31.1（百分数语义，不除 100）。"""
    if raw is None:
        return None, UNIT_PERCENT
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw), UNIT_PERCENT
    text = str(raw).strip()
    if not text:
        return None, UNIT_PERCENT
    m = _PCT_RE.match(text)
    if m:
        return float(m.group(1)), UNIT_PERCENT
    try:
        return float(text.replace(",", "")), UNIT_PERCENT
    except ValueError:
        return None, UNIT_PERCENT


def parse_published_at(raw: object) -> Tuple[Optional[str], str]:
    """解析 '2026年10月13日18时10分36秒' 等中文日期。

    返回 (ISO 字符串, 原始文本)。无法解析时返回 (None, 原文)。
    """
    if raw is None:
        return None, ""
    text = str(raw).strip()
    if not text:
        return None, ""
    m = re.match(
        r"^(\d{4})年(\d{1,2})月(\d{1,2})日"
        r"(?:(\d{1,2})时(\d{1,2})分(\d{1,2})秒)?",
        text,
    )
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4) or 0)
        mm = int(m.group(5) or 0)
        ss = int(m.group(6) or 0)
        try:
            return (
                f"{y:04d}-{mo:02d}-{d:02d}T{hh:02d}:{mm:02d}:{ss:02d}",
                text,
            )
        except ValueError:
            return None, text
    m = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日$", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return f"{y:04d}-{mo:02d}-{d:02d}T00:00:00", text
        except ValueError:
            return None, text
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return f"{y:04d}-{mo:02d}-{d:02d}T00:00:00", text
        except ValueError:
            return None, text
    return None, text


def normalize_published_for_match(raw: object) -> str:
    """用于匹配的数字日期片段（与阶段 1 的 _normalize_pub 一致）。"""
    iso, _ = parse_published_at(raw)
    if iso:
        return "".join(ch for ch in iso[:10] if ch.isdigit())
    text = str(raw or "").strip()
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)
    if m:
        return f"{int(m.group(1)):04d}{int(m.group(2)):02d}{int(m.group(3)):02d}"
    return "".join(ch for ch in text if ch.isdigit())


__all__ = [
    "UNIT_COUNT",
    "UNIT_PERCENT",
    "UNIT_RATIO",
    "UNIT_SECONDS",
    "UNIT_UNKNOWN",
    "display_unit",
    "normalize_published_for_match",
    "parse_count",
    "parse_published_at",
    "parse_ratio_like",
    "parse_ratio_percent_change",
    "parse_seconds",
]
