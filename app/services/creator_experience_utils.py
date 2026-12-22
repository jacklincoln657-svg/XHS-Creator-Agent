"""创作者真实经历 / 虚构授权的真值判定（避免占位符假阳性）。"""

from __future__ import annotations

from typing import Any, Optional

# 整串相等才视为「未提供」；禁止子串「无」模糊匹配
_EMPTY_EXPERIENCE_TOKENS = frozenset(
    {
        "",
        "（无）",
        "(无)",
        "无",
        "没有",
        "暂无",
        "n/a",
        "N/A",
        "none",
        "None",
        "NULL",
        "null",
    }
)


def is_provided_creator_experience(text: Optional[str]) -> bool:
    """是否提供了可用的创作者真实经历文本。

    精确排除 None / 空白 / 常见占位符整串；不把「无」当子串匹配。
    """
    if text is None:
        return False
    s = str(text).strip()
    if not s:
        return False
    if s in _EMPTY_EXPERIENCE_TOKENS:
        return False
    return True


def coerce_allow_fictional_experience(value: Any, *, default: bool = True) -> bool:
    """任务级 allow_fictional_experience；缺省 / 无法解析时回落 default（产品默认 True）。"""
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    s = str(value).strip().lower()
    if s in {"1", "true", "yes", "y", "on"}:
        return True
    if s in {"0", "false", "no", "n", "off"}:
        return False
    return bool(default)


__all__ = [
    "is_provided_creator_experience",
    "coerce_allow_fictional_experience",
]
