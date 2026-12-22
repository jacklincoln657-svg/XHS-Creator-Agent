"""小红书主页 / 笔记 URL 白名单规范化。任意外链不得交给浏览器。"""

from __future__ import annotations

import re
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlparse, urlunparse

ALLOWED_HOSTS = frozenset({"www.xiaohongshu.com", "xiaohongshu.com"})
_PROFILE_RE = re.compile(r"^/user/profile/([a-zA-Z0-9]+)", re.I)
_NOTE_PATH_RE = re.compile(
    r"^/(?:explore|discovery/item|search_result)/([a-zA-Z0-9]{16,})",
    re.I,
)
# 主页卡片真实链：/user/profile/{uid}/{note_id}?xsec_token=...
_PROFILE_NOTE_RE = re.compile(
    r"^/user/profile/[a-zA-Z0-9]+/([a-zA-Z0-9]{16,})",
    re.I,
)
_NOTE_ID_RE = re.compile(r"[a-zA-Z0-9]{16,}")


class UrlNotAllowed(ValueError):
    pass


def _host_ok(netloc: str) -> bool:
    h = (netloc or "").lower().split(":")[0]
    if h.startswith("www."):
        return h in ALLOWED_HOSTS
    return h in ALLOWED_HOSTS or ("www." + h) in ALLOWED_HOSTS


def _parse(raw: str):
    text = (raw or "").strip()
    if not text:
        raise UrlNotAllowed("空链接")
    if text.startswith("//"):
        text = "https:" + text
    if not re.match(r"^https?://", text, re.I):
        if "xiaohongshu.com" in text:
            text = "https://" + text.lstrip("/")
        else:
            raise UrlNotAllowed("不是 http(s) 链接")
    p = urlparse(text)
    if p.scheme not in ("http", "https"):
        raise UrlNotAllowed("不支持的协议")
    if not _host_ok(p.netloc):
        raise UrlNotAllowed("只允许 xiaohongshu.com 公开页")
    return p


def parse_homepage_url(raw: str) -> Tuple[str, str]:
    """返回 (规范化主页 URL 不含多余 query, user_id)。"""
    p = _parse(raw)
    m = _PROFILE_RE.match(p.path or "")
    if not m:
        raise UrlNotAllowed("不是小红书账号主页（需要 /user/profile/{id}）")
    uid = m.group(1)
    canon = urlunparse(("https", "www.xiaohongshu.com", f"/user/profile/{uid}", "", "", ""))
    return canon, uid


def parse_note_url(raw: str) -> Tuple[str, str]:
    """返回 (规范化笔记 URL, note_id)。search_result 仅当路径含笔记 id 时接受。"""
    p = _parse(raw)
    path = p.path or ""
    m = _NOTE_PATH_RE.match(path) or _PROFILE_NOTE_RE.match(path)
    if not m:
        raise UrlNotAllowed("不是支持的笔记详情链接")
    nid = m.group(1)
    # 保留 xsec_token（详情页常需要），丢掉无关分享参数
    qs = parse_qs(p.query or "")
    keep = []
    for key in ("xsec_token", "xsec_source"):
        if qs.get(key):
            keep.append(f"{key}={qs[key][0]}")
    query = "&".join(keep)
    kind = "explore"
    if "/discovery/item/" in path.lower():
        kind = "discovery/item"
    elif "/search_result/" in path.lower():
        kind = "search_result"
    canon = urlunparse(
        ("https", "www.xiaohongshu.com", f"/{kind}/{nid}", "", query, "")
    )
    return canon, nid


def try_parse_note_href(href: str) -> Optional[Tuple[str, str]]:
    try:
        if not href:
            return None
        if href.startswith("/"):
            href = "https://www.xiaohongshu.com" + href
        return parse_note_url(href)
    except UrlNotAllowed:
        return None


def extract_note_urls_from_hrefs(hrefs: list, *, limit: int = 24) -> list:
    """从任意 href 列表抽出规范化笔记 URL（去重保序；同 id 优先保留带 xsec_token 的）。"""
    order: list = []
    by_id = {}
    for h in hrefs or []:
        parsed = try_parse_note_href(str(h or ""))
        if not parsed:
            continue
        url, nid = parsed
        prev = by_id.get(nid)
        if prev is None:
            order.append(nid)
            by_id[nid] = url
        elif "xsec_token=" in url and "xsec_token=" not in prev:
            by_id[nid] = url
    out = [{"url": by_id[nid], "note_id": nid} for nid in order[: max(1, int(limit))]]
    return out
