# -*- coding: utf-8 -*-
"""
外部事实研究：网页证据客户端（Tavily 搜索 + 受控拉页）。

移植自 cyber_lobster_api_fusion/apitools/web/client.py（该工程已在真实使用中验证），
按本项目约定改造：
  · 去掉 util.env.load_project_env，改用 app.core.config.settings + 多级 .env 回退
  · 增加**重定向后二次 SSRF 校验**（初始 URL 与最终 URL 都必须过 _host_ok）
  · 零新增依赖：Tavily 走 urllib 直调 REST API，不引入 tavily-python

证据纪律（固定写入产出，勿删）：
  · 外部事实只能依据 cards[].snippet
  · 冲突则并列来源并标不确定
  · 禁止用训练记忆补版本号/日期
"""

from __future__ import annotations

import gzip
import json
import os
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from app.models.external_facts import (
    SOURCE_TYPE_AUTHORITY,
    SOURCE_TYPE_COMMUNITY,
    SOURCE_TYPE_MEDIA,
    SOURCE_TYPE_OFFICIAL,
    SOURCE_TYPE_UNKNOWN,
    SOURCE_TYPE_USER,
)

_UA = "xhs_content_agent_external_research/0.1 (+personal-agent)"
TAVILY_ENDPOINT = "https://api.tavily.com/search"

EVIDENCE_CARD_KEYS = ("title", "url", "snippet", "site", "kind", "claim_id")

# 抓取时跳过的标签（导航/页脚等噪声）
SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "nav", "footer", "header"}

_BLOCKED_HOSTS = {"127.0.0.1", "0.0.0.0", "::1", "localhost"}

# 搜索结果与抓取正文的长度上限
SEARCH_SNIPPET_CHARS = 420
PAGE_EXCERPT_CHARS = 2800

# 项目根与父目录 .env 回退
_ROOT = Path(__file__).resolve().parents[2]
_PARENT_ENV = _ROOT.parents[1] / ".env"


# ── 配置 ───────────────────────────────────────────────────────────────
def _read_env_value(key: str) -> str:
    """读取单个 env 变量：进程环境 → 项目 .env → 父目录 .env。不打印值。"""
    val = (os.environ.get(key) or "").strip()
    if val:
        return val
    for env_path in (_ROOT / ".env", _PARENT_ENV):
        if not env_path.exists():
            continue
        try:
            lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() != key:
                continue
            v = v.strip().strip('"').strip("'")
            if v:
                return v
    return ""


def tavily_api_key() -> str:
    return _read_env_value("TAVILY_API_KEY")


def tavily_configured() -> bool:
    return bool(tavily_api_key())


def _fetch_allowlist() -> set[str]:
    raw = _read_env_value("WEB_FETCH_ALLOWLIST")
    if not raw:
        return set()
    return {x.strip().lower().lstrip(".") for x in raw.split(",") if x.strip()}


def _host_ok(host: str, *, for_fetch: bool) -> bool:
    """SSRF 基础检查：拒绝 localhost / 内网段；抓取时可选域名白名单。"""
    h = (host or "").lower().strip(".")
    if not h or h in _BLOCKED_HOSTS or h.endswith(".local"):
        return False
    if re.match(r"^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[0-1])\.)", h):
        return False
    if h == "169.254.169.254":  # 云元数据服务
        return False
    allow = _fetch_allowlist()
    if for_fetch and allow:
        return any(h == a or h.endswith("." + a) for a in allow)
    return True


def url_allowed(url: str) -> bool:
    """对外暴露：判断一个 URL 是否允许抓取（含初始地址）。"""
    if not url or not url.startswith(("http://", "https://")):
        return False
    host = urlparse(url).hostname or ""
    return _host_ok(host, for_fetch=True)


# ── HTTP ───────────────────────────────────────────────────────────────
class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向后**重新校验**目标地址，避免 SSRF 绕过。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        host = urlparse(newurl).hostname or ""
        if not _host_ok(host, for_fetch=True):
            raise urllib.error.URLError(f"redirect blocked: {host}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler())


def _http_get(url: str, *, timeout: float = 20.0) -> tuple[bytes, str, str]:
    hdrs = {
        "User-Agent": _UA,
        "Accept": "application/json,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            final_url = resp.geturl()
            return resp.read(), ctype, final_url
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"network error: {e.reason}") from e


def _http_post_json(url: str, body: Dict[str, Any], *, timeout: float = 30.0) -> Any:
    raw_body = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_body,
        headers={"User-Agent": _UA, "Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _decode_json_body(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"network error: {e.reason}") from e


def _decode_json_body(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        try:
            return json.loads(gzip.decompress(raw).decode("utf-8", errors="replace"))
        except Exception as e:
            raise RuntimeError(f"response not JSON: {e}") from e


# ── 证据卡 ─────────────────────────────────────────────────────────────
def to_evidence_card(
    *,
    title: str,
    url: str,
    snippet: str,
    kind: str,
    claim_id: str = "",
    source_type: str = SOURCE_TYPE_UNKNOWN,
) -> Dict[str, Any]:
    site = (urlparse(url).netloc or "").lower()
    limit = SEARCH_SNIPPET_CHARS if kind == "search_snippet" else PAGE_EXCERPT_CHARS
    return {
        "title": (title or site or "untitled")[:160],
        "url": url,
        "snippet": (snippet or "")[:limit],
        "site": site,
        "kind": kind,
        "claim_id": claim_id,
        "source_type": source_type,
    }


def slim_evidence_payload(cards: List[Dict[str, Any]], *, query: str = "") -> Dict[str, Any]:
    return {
        "source": "web_evidence",
        "query": query or None,
        "card_fields": list(EVIDENCE_CARD_KEYS),
        "cards": cards,
        "usage_note": (
            "外部事实只能依据 cards[].snippet；冲突则并列来源并标不确定；"
            "禁止用训练记忆补版本号/日期；"
            "snippet 为空表示该页无可读正文（多为 JS 渲染），应换 URL 而非下结论。"
        ),
    }


# ── 来源类型判定 ───────────────────────────────────────────────────────
_OFFICIAL_SUFFIXES = (
    ".gov.cn",
    ".gov",
    ".org.cn",
    ".edu.cn",
    ".mil.cn",
)
_AUTHORITY_HINTS = ("court.gov", "12306.cn", "mps.gov", "samr.gov", "miit.gov", "mofcom.gov")
_MEDIA_HINTS = (
    "news.",
    "xinhuanet",
    "people.com.cn",
    "people.cn",
    "cctv.com",
    "chinanews",
    "sina.com.cn",
    "163.com",
    "qq.com",
    "sohu.com",
    "ifeng.com",
    "thepaper.cn",
    "36kr.com",
    "yicai.com",
)
_COMMUNITY_HINTS = (
    "zhihu.com",
    "bilibili.com",
    "douban.com",
    "xiaohongshu.com",
    "weibo.com",
    "tieba.baidu.com",
    "reddit.com",
    "x.com",
    "twitter.com",
    "facebook.com",
    "instagram.com",
)
_USER_HINTS = ("baike.baidu.com", "zh.wikipedia.org", "wiki.", "kuku.baidu.com")

# 明确**不是**官方的「伪官方」域名：百科 / 本地宝 / 聚合站 /
# 第三方攻略站。它们常自称官方，实际是二手内容。
_SECONDARY_HOST_HINTS = (
    "baike.baidu.com",
    "kuku.baidu.com",
    "bendibao.com",
    "goapk.com",
    "nkzy.com",
    "xfb315.com",
    "taobao.com",
    "tmall.com",
    "jd.com",
    "eastmoney.com",
)

# 真正的官方域名白名单（只认这些，命中即 official）
_OFFICIAL_HOSTS = (
    "damai.cn",
    "alipay.com",
    "alipayobjects.com",
    "12306.cn",
)


def _is_official_host(host: str) -> bool:
    """严格判定官方域名：白名单命中才算 official。

    刻意**保守**：宁可不判为 official（标 unknown），也不把百科/本地宝/
    第三方攻略站误判成官方——误判会让二手内容冒充官方依据。
    """
    if not host:
        return False
    # 淘宝协议条款域（terms.alicdn.com）承载大麦 VIP 协议
    if host.endswith("terms.alicdn.com"):
        return True
    for h in _OFFICIAL_HOSTS:
        if host == h or host.endswith("." + h):
            return True
    return False


def classify_source_type(url: str, *, title: str = "", snippet: str = "") -> str:
    """按域名/内容线索粗分来源类型。

    **这只是分类，不是可信标签**：官方来源也可能只提供部分支持，
    是否支持某条主张仍需逐条核对原文。
    """
    host = (urlparse(url).hostname or "").lower()
    text = f"{title} {snippet}".lower()
    if not host:
        return SOURCE_TYPE_UNKNOWN

    # 1) 伪官方 / 二手域先排除（否则百科、本地宝会被当成官方）
    if any(h in host for h in _SECONDARY_HOST_HINTS):
        if "wikipedia" in host:
            return SOURCE_TYPE_COMMUNITY
        return SOURCE_TYPE_MEDIA

    # 2) 官方白名单
    if _is_official_host(host) or host.endswith(_OFFICIAL_SUFFIXES):
        return SOURCE_TYPE_OFFICIAL
    if any(h in host for h in _AUTHORITY_HINTS):
        return SOURCE_TYPE_OFFICIAL
    if any(h in host for h in _COMMUNITY_HINTS):
        return SOURCE_TYPE_COMMUNITY
    if any(h in host for h in _USER_HINTS):
        return SOURCE_TYPE_COMMUNITY
    if any(h in host for h in _MEDIA_HINTS):
        return SOURCE_TYPE_MEDIA
    if "官方" in text and ("规则" in text or "须知" in text or "协议" in text):
        return SOURCE_TYPE_MEDIA
    return SOURCE_TYPE_UNKNOWN


# ── HTML 抽取 ──────────────────────────────────────────────────────────
class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._chunks: List[str] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in SKIP_TAGS:
            self._skip += 1
        if t == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        if t == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self._skip:
            return
        s = data.strip()
        if s:
            self._chunks.append(s)


def html_to_text(page: str, max_chars: int = PAGE_EXCERPT_CHARS) -> tuple[str, str]:
    parser = _TextExtractor()
    try:
        parser.feed(page)
        parser.close()
    except Exception:
        pass
    title = re.sub(r"\s+", " ", parser.title).strip()
    body = re.sub(r"\s+", " ", " ".join(parser._chunks)).strip()
    if len(body) > max_chars:
        body = body[: max_chars - 1] + "…"
    return title, body


# ── 搜索 ───────────────────────────────────────────────────────────────
# 摘要可读性判定：商品详情页常返回前端 JSON 配置片段
# （如 "appNeedUpGrade":false,"buyBtnStatus":303），这类噪声不能当证据。
_NOISE_PATTERNS = (
    '"appNeedUpGrade"',
    '"buyBtnStatus"',
    '"hasItemCouponTag"',
    '"buyBtnOrigin"',
    '{"appNeedUpGrade"',
)

# 中文正文密度下限：中文网页通常有大量连续汉字
_CJK = r"一-鿿"
_CJK_RE = re.compile(f"[{_CJK}]")


def _snippet_is_readable(snippet: str) -> bool:
    """判断摘要是否含可读正文（而非前端 JSON / 导航噪声）。"""
    s = (snippet or "").strip()
    if len(s) < 40:
        return False
    if any(p in s for p in _NOISE_PATTERNS):
        # 噪声占比过高即判不可读
        noise_hits = sum(1 for p in _NOISE_PATTERNS if p in s)
        if noise_hits >= 2 or s.count('"') > len(s) * 0.1:
            return False
    # 至少要有一些连续中文，或较长的英文句子
    if len(_CJK_RE.findall(s)) >= 20:
        return True
    if len(s) >= 200 and s.count(" ") >= 20:
        return True
    return False


def _mark_unreadable(snippet: str) -> str:
    """给不可读摘要加显式标记，避免 Agent 误当证据。"""
    s = (snippet or "").strip()
    return (
        "[无可读正文：多为前端 JSON 配置片段，不可作为证据] "
        + s[:120]
    )


def web_search(
    query: str,
    *,
    max_results: int = 5,
    include_domains: Optional[List[str]] = None,
    search_depth: str = "advanced",
    claim_id: str = "",
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """Tavily 搜索。返回 {"query", "engine", "cards"}。"""
    q = (query or "").strip()
    if not q:
        raise ValueError("query is empty")
    key = tavily_api_key()
    if not key:
        raise RuntimeError("Set TAVILY_API_KEY in project root .env (or parent agent项目/.env).")

    n = max(1, min(int(max_results or 5), 8))
    payload: Dict[str, Any] = {
        "api_key": key,
        "query": q,
        "search_depth": search_depth,
        "max_results": n,
        "include_answer": False,
        "include_raw_content": False,
    }
    if include_domains:
        payload["include_domains"] = include_domains

    data = _http_post_json(TAVILY_ENDPOINT, payload, timeout=timeout)

    cards: List[Dict[str, Any]] = []
    seen_urls = set()
    for item in data.get("results") or []:
        link = (item.get("url") or "").strip()
        if not link.startswith("http"):
            continue
        host = urlparse(link).hostname or ""
        if not _host_ok(host, for_fetch=False):
            continue
        # include_domains 时 http/https 会重复出现，按 URL 去重
        dedup_key = link.replace("http://", "https://").rstrip("/")
        if dedup_key in seen_urls:
            continue
        seen_urls.add(dedup_key)

        title = (item.get("title") or "").strip()
        snippet = (item.get("content") or "").strip()
        if not _snippet_is_readable(snippet):
            # 无可读正文的摘要（如商品页返回的前端 JSON 配置片段）
            # 保留卡片但标注，避免 Agent 把噪声当证据。
            snippet = _mark_unreadable(snippet)
        cards.append(
            to_evidence_card(
                title=title,
                url=link,
                snippet=snippet,
                kind="search_snippet",
                claim_id=claim_id,
                source_type=classify_source_type(link, title=title, snippet=snippet),
            )
        )
    if not cards:
        raise RuntimeError("Tavily returned 0 usable results; try another query.")
    return {"query": q, "engine": "tavily", "cards": cards}


# ── 抓取 ───────────────────────────────────────────────────────────────
def web_fetch(
    url: str,
    *,
    max_chars: int = PAGE_EXCERPT_CHARS,
    claim_id: str = "",
    timeout: float = 20.0,
) -> Dict[str, Any]:
    """抓取单个网页正文，返回一张证据卡。

    - 初始 URL 与**重定向后的最终地址**都过 SSRF 校验
    - 正文为空（JS 渲染/反爬）时返回 ok=False + 空 snippet，让 Agent 换 URL
    """
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        raise ValueError("url must be http(s)")
    host = urlparse(u).hostname or ""
    if not _host_ok(host, for_fetch=True):
        allow = _fetch_allowlist()
        if allow:
            raise RuntimeError(f"host '{host}' not in WEB_FETCH_ALLOWLIST")
        raise RuntimeError(f"host '{host}' is blocked")

    raw, ctype, final_url = _http_get(u, timeout=timeout)
    if ctype and not any(x in ctype for x in ("html", "text", "xml", "json")):
        raise RuntimeError(f"unsupported content-type: {ctype}")

    text = raw.decode("utf-8", errors="replace")
    if "json" in ctype and text.lstrip().startswith(("{", "[")):
        title, body = host, text[:max_chars]
    else:
        title, body = html_to_text(text, max_chars=max_chars)

    card = to_evidence_card(
        title=title or host,
        url=final_url or u,
        snippet=body,
        kind="page_excerpt",
        claim_id=claim_id,
        source_type=classify_source_type(final_url or u, title=title, snippet=body),
    )
    return {
        "url": u,
        "final_url": final_url,
        "engine": "web_fetch",
        "ok": bool(body.strip()),
        "empty_reason": "" if body.strip() else "no_extractable_text(js_render_or_antibot)",
        "cards": [card] if body.strip() else [],
        "card": card,
    }


__all__ = [
    "EVIDENCE_CARD_KEYS",
    "PAGE_EXCERPT_CHARS",
    "SEARCH_SNIPPET_CHARS",
    "classify_source_type",
    "html_to_text",
    "slim_evidence_payload",
    "tavily_api_key",
    "tavily_configured",
    "to_evidence_card",
    "url_allowed",
    "web_fetch",
    "web_search",
]
