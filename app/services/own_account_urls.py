"""自有账号公开笔记 URL：保留主页 profile 形态，禁止改写成 explore。

外部账号采集的 ``parse_note_url`` 会把
``/user/profile/{uid}/{noteId}`` canonical 成 ``/explore/{noteId}``，
P0 实测该改写可触发 SECURITY_BLOCK。自有账号深读/评论必须走本模块。
"""

from __future__ import annotations

import re
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlparse, urlunparse

from app.services.creator_reference_urls import UrlNotAllowed, parse_homepage_url

_PROFILE_NOTE_RE = re.compile(
    r"^/user/profile/([a-zA-Z0-9]+)/([a-zA-Z0-9]{16,})",
    re.I,
)
_NOTE_PATH_RE = re.compile(
    r"^/(?:explore|discovery/item|search_result)/([a-zA-Z0-9]{16,})",
    re.I,
)
_NOTE_ID_RE = re.compile(r"^[a-zA-Z0-9]{16,}$")


def extract_note_id(url_or_id: Optional[str]) -> str:
    raw = (url_or_id or "").strip()
    if not raw:
        return ""
    if _NOTE_ID_RE.match(raw):
        return raw
    try:
        p = urlparse(raw if "://" in raw else "https://www.xiaohongshu.com" + raw)
    except Exception:
        return ""
    path = p.path or ""
    m = _PROFILE_NOTE_RE.match(path) or _NOTE_PATH_RE.match(path)
    if m:
        return m.group(m.lastindex or 1)
    last = path.rstrip("/").split("/")[-1] if path else ""
    return last if _NOTE_ID_RE.match(last) else ""


def keep_fetch_note_url(raw: str) -> Tuple[str, str]:
    """返回 (用于深读/评论的 URL, note_id)。

    - profile 笔记路径原样保留（含 uid + noteId + xsec_*）
    - explore / discovery / search_result 仅清理无关 query，不跨形态改写
    """
    text = (raw or "").strip()
    if not text:
        raise UrlNotAllowed("空链接")
    if text.startswith("//"):
        text = "https:" + text
    if not re.match(r"^https?://", text, re.I):
        if "xiaohongshu.com" in text or text.startswith("/"):
            text = "https://www.xiaohongshu.com" + (
                text if text.startswith("/") else "/" + text.lstrip("/")
            )
        else:
            raise UrlNotAllowed("不是 http(s) 链接")
    p = urlparse(text)
    host = (p.netloc or "").lower().split(":")[0]
    if host.startswith("www."):
        host_ok = host in {"www.xiaohongshu.com", "xiaohongshu.com"}
    else:
        host_ok = host in {"xiaohongshu.com", "www.xiaohongshu.com"} or (
            "www." + host
        ) in {"www.xiaohongshu.com"}
    if p.scheme not in ("http", "https") or not host_ok:
        raise UrlNotAllowed("只允许 xiaohongshu.com 公开页")

    path = p.path or ""
    qs = parse_qs(p.query or "")
    keep = []
    for key in ("xsec_token", "xsec_source"):
        if qs.get(key):
            keep.append(f"{key}={qs[key][0]}")
    query = "&".join(keep)

    pm = _PROFILE_NOTE_RE.match(path)
    if pm:
        uid, nid = pm.group(1), pm.group(2)
        canon = urlunparse(
            (
                "https",
                "www.xiaohongshu.com",
                f"/user/profile/{uid}/{nid}",
                "",
                query,
                "",
            )
        )
        return canon, nid

    nm = _NOTE_PATH_RE.match(path)
    if nm:
        nid = nm.group(1)
        kind = "explore"
        low = path.lower()
        if "/discovery/item/" in low:
            kind = "discovery/item"
        elif "/search_result/" in low:
            kind = "search_result"
        canon = urlunparse(
            ("https", "www.xiaohongshu.com", f"/{kind}/{nid}", "", query, "")
        )
        return canon, nid

    raise UrlNotAllowed("不是支持的笔记详情链接")


def normalize_url_key(url: Optional[str]) -> str:
    """关联用次级键：去掉 query 后的 https 路径（小写 host）。"""
    if not url:
        return ""
    try:
        _, nid = keep_fetch_note_url(url)
        return f"note:{nid}"
    except UrlNotAllowed:
        return ""


__all__ = [
    "UrlNotAllowed",
    "parse_homepage_url",
    "extract_note_id",
    "keep_fetch_note_url",
    "normalize_url_key",
]
