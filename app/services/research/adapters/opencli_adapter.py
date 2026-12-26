"""OpenCLI（Agent-Reach 桌面首选后端）适配器。

说明：
- 这不是官方 API，也不是自动提速引擎；是否更快要靠 benchmark。
- 需要本机已安装 opencli，且 Chrome + OpenCLI 扩展会话可用。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.services.research.adapters.base import (
    AdapterCommentsResult,
    AdapterNoteDetail,
    AdapterSearchHit,
    AdapterSearchResult,
)
from app.services.research.opencli_limits import (
    OPENCLI_COMMENT_TIMEOUT_SEC,
    OPENCLI_NOTE_TIMEOUT_SEC,
    OPENCLI_RISK_CONTROL_ERROR_MARKERS,
    OPENCLI_SESSION_ERROR_MARKERS,
)

logger = logging.getLogger(__name__)


class OpenCLITimeoutError(RuntimeError):
    """Python 外层 asyncio.wait_for 超时（子进程已被尝试终止）。"""

    def __init__(self, message: str, *, timeout_sec: float, cmd_args: Sequence[str]):
        super().__init__(message)
        self.timeout_sec = timeout_sec
        # 勿用 self.args：会覆盖 BaseException.args，导致 str(e) 变成命令参数
        self.cmd_args = list(cmd_args)
        self.kind = "outer_timeout"


class OpenCLISessionError(RuntimeError):
    """扩展会话 / Bridge 疑似失效（如 Detached）。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.kind = "session"


class OpenCLICommandError(RuntimeError):
    """OpenCLI 进程返回的业务失败（含其内部 timed out）。"""

    def __init__(self, message: str, *, inner_timeout: bool = False):
        super().__init__(message)
        self.kind = "inner_timeout" if inner_timeout else "command"
        self.inner_timeout = inner_timeout


def classify_opencli_error_message(msg: str) -> str:
    """返回 outer_timeout | session | inner_timeout | command。"""
    text = msg or ""
    low = text.lower()
    if "opencli timeout after" in low or text.startswith("opencli timeout after"):
        return "outer_timeout"
    if any(m in low for m in OPENCLI_SESSION_ERROR_MARKERS):
        return "session"
    # 阶段六 A6-10：风控 / 限流 / 签名失效 —— 与会话失效同等处理，
    # 命中后同 session 的后续请求会连坐失败，应尽快停止而非逐篇超时。
    if any(m in low for m in OPENCLI_RISK_CONTROL_ERROR_MARKERS):
        return "session"
    if "timed out" in low or "timeout" in low:
        return "inner_timeout"
    return "command"


def is_session_failure(msg: Optional[str]) -> bool:
    return classify_opencli_error_message(msg or "") == "session"


def _resolve_opencli_cmd(explicit: Optional[str] = None) -> List[str]:
    """解析 opencli 启动命令。

    Windows 必须优先用 ``node main.js``，不能走 ``opencli.cmd`` + shell：
    笔记 URL 含 ``&xsec_source=``，会被 cmd 拆成第二条命令导致详情失败。

    ⚠️ 配置优先：``NODE_BINARY`` / ``OPENCLI_MAIN_JS``（见 `app/core/config.py`）。
    配置了就**只用配置的**，路径无效直接抛错；不配置才走下面的自动查找。
    静默回退会让人以为配置生效，实际跑的是另一份二进制。
    """
    from app.core.config import settings

    def _configured(value: Optional[str], label: str) -> Optional[str]:
        raw = str(value or "").strip()
        if not raw:
            return None
        p = Path(raw)
        if not p.exists():
            raise RuntimeError(
                f"配置的 {label} 路径不存在：{raw}。"
                f"请修正 .env，或删掉该项以使用自动查找。"
            )
        return str(p)

    cfg_node = _configured(settings.node_binary, "NODE_BINARY")
    cfg_js = _configured(settings.opencli_main_js, "OPENCLI_MAIN_JS")
    if cfg_js:
        return [cfg_node or "node", cfg_js]

    # 优先系统 Node，避免误用 Cursor 自带 helpers\node.EXE（会导致 opencli 异常退出）
    node_candidates = [
        Path(os.environ.get("ProgramFiles", "")) / "nodejs" / "node.exe",
        Path(shutil.which("node") or ""),
    ]
    node = cfg_node or "node"
    if not cfg_node:
        for n in node_candidates:
            if not n or not str(n):
                continue
            # 跳过 Cursor 内置 node
            if "cursor" in str(n).lower() and "helpers" in str(n).lower():
                continue
            if n.exists():
                node = str(n)
                break
    if explicit:
        p = Path(explicit)
        if p.suffix.lower() == ".js":
            return [node, str(p)]
        if p.suffix.lower() == ".exe":
            return [str(p)]

    npm = Path(os.environ.get("APPDATA", "")) / "npm"
    which = shutil.which("opencli")
    js_candidates: List[Path] = []
    # 优先 which 所在前缀（通常是已升级的 node_global 2.x）
    if which:
        base = Path(which).resolve().parent
        js_candidates.append(
            base / "node_modules" / "@jackwener" / "opencli" / "dist" / "src" / "main.js"
        )
    js_candidates.extend(
        [
            npm / "node_modules" / "@jackwener" / "opencli" / "dist" / "src" / "main.js",
        ]
    )

    for js in js_candidates:
        if js.exists():
            return [node, str(js)]

    # 最后才退回 .cmd（仅无 URL 参数的命令可用，含 & 的会坏）
    cmd = npm / "opencli.cmd"
    if cmd.exists():
        return [str(cmd)]
    return [explicit or "opencli"]



def _parse_number(text: Any) -> Optional[int]:
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return int(text)
    s = str(text).strip().replace(",", "")
    if not s:
        return None
    low = s.lower()
    m = re.search(r"(\d+(?:\.\d+)?)", low)
    if not m:
        return None
    val = float(m.group(1))
    if "万" in s or "w" in low:
        val *= 10000
    elif "k" in low:
        val *= 1000
    return int(val)


def _pick(d: Dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    # nested common shapes
    for nest in ("note", "data", "item"):
        if isinstance(d.get(nest), dict):
            got = _pick(d[nest], *keys)
            if got not in (None, ""):
                return got
    return None


class OpenCLIRecallAdapter:
    name = "opencli"

    def __init__(
        self,
        opencli_bin: Optional[str] = None,
        timeout_sec: float = 120.0,
        *,
        note_timeout_sec: float = OPENCLI_NOTE_TIMEOUT_SEC,
        comment_timeout_sec: float = OPENCLI_COMMENT_TIMEOUT_SEC,
    ):
        self._cmd_prefix = _resolve_opencli_cmd(opencli_bin)
        # 兼容旧调用：search 等仍用 timeout_sec
        self.timeout_sec = timeout_sec
        self.note_timeout_sec = note_timeout_sec
        self.comment_timeout_sec = comment_timeout_sec

    async def _kill_proc(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            proc.kill()
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except Exception:
            pass
        # 尽量排空管道，避免未回收的 communicate
        try:
            await asyncio.wait_for(proc.communicate(), timeout=2.0)
        except Exception:
            pass

    async def _run_json(self, args: List[str], *, timeout_sec: Optional[float] = None) -> Any:
        limit = self.timeout_sec if timeout_sec is None else float(timeout_sec)
        cmd: Sequence[str] = [*self._cmd_prefix, *args, "-f", "json"]
        # 始终用 exec，避免 Windows shell 把 URL 里的 & 拆开
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=limit)
        except asyncio.TimeoutError as e:
            await self._kill_proc(proc)
            raise OpenCLITimeoutError(
                f"opencli timeout after {limit}s: {' '.join(args)}",
                timeout_sec=limit,
                cmd_args=args,
            ) from e
        except asyncio.CancelledError:
            await self._kill_proc(proc)
            raise

        text = (stdout or b"").decode("utf-8", errors="replace").strip()
        err_text = (stderr or b"").decode("utf-8", errors="replace").strip()

        payload = None
        if text:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                lines = [ln for ln in text.splitlines() if ln.strip().startswith(("{", "["))]
                if lines:
                    payload = json.loads(lines[-1])

        # OpenCLI 2.x：失败时常把 {ok:false,error:...} 打在 stdout
        if isinstance(payload, dict) and payload.get("ok") is False:
            err = payload.get("error") or {}
            if isinstance(err, dict):
                msg = err.get("message") or err.get("code") or str(err)
            else:
                msg = str(err)
            full = f"opencli failed: {msg}"
            kind = classify_opencli_error_message(full)
            if kind == "session":
                raise OpenCLISessionError(full)
            raise OpenCLICommandError(full, inner_timeout=(kind == "inner_timeout"))

        if proc.returncode != 0:
            full = (
                f"opencli failed ({proc.returncode}): "
                f"{err_text or text or 'no output'}"[:800]
            )
            kind = classify_opencli_error_message(full)
            if kind == "session":
                raise OpenCLISessionError(full)
            raise OpenCLICommandError(full, inner_timeout=(kind == "inner_timeout"))

        if payload is not None:
            # 成功时可能是 {ok:true,data:...} 或直接 list/dict
            if isinstance(payload, dict) and payload.get("ok") is True and "data" in payload:
                return payload.get("data")
            return payload

        if not text:
            return None
        raise OpenCLICommandError(f"opencli returned non-json: {text[:400]}")

    def _normalize_hits(self, payload: Any, limit: int) -> List[AdapterSearchHit]:
        rows: List[Any]
        if payload is None:
            rows = []
        elif isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            for key in ("items", "results", "notes", "data", "feeds", "list"):
                if isinstance(payload.get(key), list):
                    rows = payload[key]
                    break
            else:
                rows = [payload]
        else:
            rows = []

        hits: List[AdapterSearchHit] = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            url = _pick(row, "url", "note_url", "link", "href", "share_url")
            note_id = _pick(row, "note_id", "id", "noteId", "feed_id")
            if not url and note_id:
                # 无完整 URL 时先占位；读详情仍需要带 xsec_token 的完整链接
                url = str(note_id)
            if not url:
                continue
            hits.append(
                AdapterSearchHit(
                    url=str(url),
                    title=_pick(row, "title", "display_title", "desc"),
                    author=_pick(row, "author", "nickname", "user_name", "user"),
                    card_date=_pick(row, "time", "publish_time", "date", "create_time"),
                    likes=_parse_number(_pick(row, "likes", "liked_count", "like_count", "like")),
                    favorites=_parse_number(
                        _pick(
                            row,
                            "favorites",
                            "collects",
                            "collected_count",
                            "collect_count",
                            "collect",
                        )
                    ),
                    comments=_parse_number(
                        _pick(row, "comments", "comment_count", "comments_count")
                    ),
                    note_id=str(note_id or _pick(row, "id") or "") or None,
                    is_video=(
                        str(_pick(row, "type", "note_type", "content_type") or "")
                        .lower()
                        .find("video")
                        >= 0
                        if _pick(row, "type", "note_type", "content_type")
                        else None
                    ),
                    raw=row,
                )
            )
        return hits

    async def search(self, query: str, *, limit: int = 20) -> AdapterSearchResult:
        t0 = time.perf_counter()
        try:
            payload = await self._run_json(
                ["xiaohongshu", "search", query, "--limit", str(limit)]
            )
            hits = self._normalize_hits(payload, limit)
            return AdapterSearchResult(
                backend=self.name,
                query=query,
                hits=hits,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=True,
                raw_sample=payload if not isinstance(payload, list) else payload[:1],
            )
        except Exception as e:
            err = str(e)
            # OpenCLI search UI 故障时回退 feed（需 Chrome 已登录）
            if any(
                k in err
                for k in (
                    "ambiguous_option",
                    "filter layout",
                    "search_input_not_available",
                    "in-site search failed",
                )
            ):
                try:
                    feed_payload = await self._run_json(
                        ["xiaohongshu", "feed", "--limit", str(limit)]
                    )
                    hits = self._normalize_hits(feed_payload, limit)
                    # 关键词弱过滤：标题含 query 优先，否则仍返回 feed（并标明回退）
                    q = (query or "").strip().lower()
                    if q:
                        preferred = [
                            h for h in hits if q in (h.title or "").lower()
                        ]
                        if preferred:
                            hits = preferred + [h for h in hits if h not in preferred]
                    return AdapterSearchResult(
                        backend=f"{self.name}-feed-fallback",
                        query=query,
                        hits=hits[:limit],
                        elapsed_ms=(time.perf_counter() - t0) * 1000,
                        success=True,
                        error=(
                            "search UI broken (ambiguous_option); "
                            "fell back to homepage feed"
                        ),
                        raw_sample=feed_payload if not isinstance(feed_payload, list) else feed_payload[:1],
                    )
                except Exception as e2:
                    err = f"{err} | feed fallback also failed: {e2}"
            return AdapterSearchResult(
                backend=self.name,
                query=query,
                hits=[],
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=False,
                error=err,
            )

    async def fetch_note(self, note_ref: str) -> AdapterNoteDetail:
        t0 = time.perf_counter()
        try:
            payload = await self._run_json(
                ["xiaohongshu", "note", note_ref],
                timeout_sec=self.note_timeout_sec,
            )
            data = payload if isinstance(payload, dict) else {}
            # table-like {field:value} list
            if isinstance(payload, list) and payload and isinstance(payload[0], dict):
                if "field" in payload[0] and "value" in payload[0]:
                    data = {str(x.get("field")): x.get("value") for x in payload}

            return AdapterNoteDetail(
                backend=self.name,
                note_ref=note_ref,
                title=_pick(data, "title", "display_title"),
                content=_pick(data, "content", "desc", "description", "body"),
                likes=_parse_number(_pick(data, "likes", "liked_count", "like_count")),
                favorites=_parse_number(
                    _pick(
                        data,
                        "favorites",
                        "collects",
                        "collected_count",
                        "collect_count",
                    )
                ),
                comments=_parse_number(
                    _pick(data, "comments", "comment_count", "comments_count")
                ),
                author=_pick(data, "author", "nickname", "user"),
                publish_time=_pick(data, "time", "publish_time", "date"),
                url=_pick(data, "url") or (note_ref if note_ref.startswith("http") else None),
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=True,
            )
        except Exception as e:
            return AdapterNoteDetail(
                backend=self.name,
                note_ref=note_ref,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=False,
                error=str(e),
            )

    async def fetch_comments(
        self, note_ref: str, *, limit: int = 20, with_replies: bool = False
    ) -> AdapterCommentsResult:
        t0 = time.perf_counter()
        try:
            # OpenCLI: comments <note-id> --limit N
            #
            # 阶段六 A6-11 修正：此前 **limit 从未传给 opencli**，
            # 只在 Python 侧对返回结果切片 —— 于是 opencli 一直用默认 20。
            # 现把 limit 显式传下去（语义正确，且 opencli 未来支持
            # 更高上限/分页时本参数自动生效）。
            #
            # 注：`--with-replies`（楼中楼）实测可拿到 120 条，但内容多为
            # 「拉我一下」「私你」这类边角料，用户明确表示不需要 → 默认关闭。
            # **顶层评论的大量内容需靠滚动加载获取**，见
            # ``OpenCLIRecallAdapter.fetch_comments_scrolled``。
            _limit = max(1, int(limit))
            args = ["xiaohongshu", "comments", note_ref, "--limit", str(_limit)]
            if with_replies:
                args += ["--with-replies", "true"]
            payload = await self._run_json(
                args,
                timeout_sec=self.comment_timeout_sec,
            )
            rows: List[Any]
            if isinstance(payload, list):
                rows = payload
            elif isinstance(payload, dict):
                rows = (
                    payload.get("comments")
                    or payload.get("items")
                    or payload.get("data")
                    or []
                )
            else:
                rows = []
            # 楼中楼与顶层评论一起计入上限（limit 的语义是"总条数上限"）。
            comments = [r for r in rows[:limit] if isinstance(r, dict)]
            return AdapterCommentsResult(
                backend=self.name,
                note_ref=note_ref,
                comments=comments,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=True,
            )
        except Exception as e:
            return AdapterCommentsResult(
                backend=self.name,
                note_ref=note_ref,
                comments=[],
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=False,
                error=str(e),
            )

    # ── 浏览器滚动加载评论（阶段六 A6-11）────────────────────────────
    #
    # 背景：`xiaohongshu comments` 一次性调用**只能拿到首屏约 10~20 条**，
    # 即使 `--limit 50` 也如此（opencli 只读页面已渲染的内容）。
    # 但小红书笔记详情页的评论区是**懒加载**的：滚动 `.note-scroller`
    # 容器会继续请求并追加评论。
    #
    # 实测（笔记真实 2107 条评论）：
    #     不滚动            → 20 条
    #     滚到底 ×15        → 222 条
    #
    # 实现走 opencli 的 browser 命令组（open / wait / eval）：
    #   1. browser open <url> --session S   打开笔记详情页
    #   2. browser wait time N               等首屏渲染
    #   3. 反复 eval：把 .note-scroller 滚到底 → 等加载 → 计数增长
    #   4. eval 提取 .comment-item 的文本
    #
    # 注意：browser 子命令**不支持 -f json**，输出需自行解析。

    _SCROLL_JS_COUNT = "(() => document.querySelectorAll('.comment-item').length)()"
    _SCROLL_JS_STEP = (
        "(() => {"
        "const sc=document.querySelector('.note-scroller');"
        "if(!sc) return 'no-scroller';"
        "sc.scrollTop=sc.scrollHeight;"
        "sc.dispatchEvent(new Event('scroll',{bubbles:true}));"
        "return String(sc.scrollTop);"
        "})()"
    )
    _SCROLL_JS_EXTRACT = (
        "(() => {"
        "const items=[...document.querySelectorAll('.comment-item')];"
        "return JSON.stringify(items.map(el=>{"
        "  const t=(el.innerText||'').split('\\n');"
        "  const lines=t.map(s=>s.trim()).filter(Boolean);"
        "  const author=lines[0]||'';"
        "  const text=lines.find(s=>s!==author && !/^\\d{1,2}-\\d{1,2}/.test(s)"
        "    && !/^回复$/.test(s) && s!=='回复' && s!=='作者')||'';"
        "  const like=(lines.find(s=>/^\\d+(\\.\\d+)?[万w]?$/.test(s))||'');"
        "  return {author, text, like};"
        "}));"
        "})()"
    )

    # 正文提取：与 hybrid_body_fetcher.DETAIL_CONTENT_SELECTORS 保持一致。
    # ⚠️ 必须返回 JSON.stringify 后的字符串：_browser_json 会把 eval 结果
    #    包成 {"ok":true,"data":...}，裸文本中的换行会被破坏。
    _BODY_JS_EXTRACT = (
        "(() => {"
        "const sels=['#detail-desc','.desc','.note-text',"
        "\"[id*='detail-desc']\",'.note-content'];"
        "for (const s of sels) {"
        "  const el=document.querySelector(s);"
        "  const t=el&&(el.innerText||'').trim();"
        "  if (t) return JSON.stringify(t);"
        "}"
        "return JSON.stringify('');"
        "})()"
    )

    async def fetch_body_in_session(self, *, session: str) -> str:
        """在**已打开**的 browser session 中取正文（不导航、不重开页面）。

        洞察采集在评论抓取时页面本就在 session 里开着，因此只需一次 eval。
        失败返回空串，不抛异常（正文缺失不影响评论进入下游）。
        """
        try:
            raw = await self._browser_json(
                ["browser", "eval", self._BODY_JS_EXTRACT, "--session", session],
                timeout_sec=60.0,
            )
        except Exception:  # noqa: BLE001
            return ""
        if not isinstance(raw, str):
            return ""
        try:
            return str(json.loads(raw) or "").strip()
        except json.JSONDecodeError:
            return raw.strip()

    async def close_session(self, session: str) -> None:
        """释放 session 的浏览器标签页租约（``browser close``）。

        ⚠️ **绝不抛异常**：释放失败不能掩盖调用方的原始采集错误。
        失败只记 debug 日志，行为等同「没释放」。
        """
        if not session:
            return
        try:
            await self._browser_json(
                ["browser", "close", "--session", session], timeout_sec=30.0
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("opencli session release failed session=%s err=%s", session, exc)

    async def _browser_json(self, args: List[str], *, timeout_sec: float) -> Any:
        """执行 opencli browser 子命令并解析其 JSON 输出。

        与 ``_run_json`` 的区别：**不追加 ``-f json``**
        （browser 子命令不接受该 flag，会直接报 unknownOption）。
        """
        limit = float(timeout_sec)
        cmd: Sequence[str] = [*self._cmd_prefix, *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=limit
            )
        except asyncio.TimeoutError as e:
            await self._kill_proc(proc)
            raise OpenCLITimeoutError(
                f"opencli timeout after {limit}s: {' '.join(args)}",
                timeout_sec=limit,
                cmd_args=args,
            ) from e

        text = (stdout or b"").decode("utf-8", errors="replace").strip()
        err_text = (stderr or b"").decode("utf-8", errors="replace").strip()
        if not text:
            raise OpenCLICommandError(
                f"opencli browser returned empty: {err_text[:200]}"
            )
        payload: Any = None
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            lines = [
                ln for ln in text.splitlines()
                if ln.strip().startswith(("{", "["))
            ]
            if lines:
                try:
                    payload = json.loads(lines[-1])
                except json.JSONDecodeError:
                    payload = None
        if payload is None:
            raise OpenCLICommandError(
                f"opencli browser returned non-json: {text[:300]}"
            )
        if isinstance(payload, dict) and payload.get("ok") is False:
            err = payload.get("error") or {}
            msg = (
                (err.get("message") or err.get("code") or str(err))
                if isinstance(err, dict) else str(err)
            )
            full = f"opencli failed: {msg}"
            kind = classify_opencli_error_message(full)
            if kind == "session":
                raise OpenCLISessionError(full)
            raise OpenCLICommandError(full, inner_timeout=(kind == "inner_timeout"))
        if isinstance(payload, dict) and payload.get("ok") is True:
            return payload.get("data")
        return payload

    async def fetch_comments_scrolled(
        self,
        note_ref: str,
        *,
        limit: int = 100,
        max_scrolls: int = 30,
        session: Optional[str] = None,
        per_scroll_wait_sec: float = 3.0,
        skip_open: bool = False,
        stall_rounds: int = 3,
        window_mode: str = "foreground",
    ) -> AdapterCommentsResult:
        """滚动加载评论（拿到远超首屏的评论量）。

        参数
        ----
        note_ref
            完整签名 URL（含 xsec_token）。
        limit
            最多返回多少条评论（硬上限）。
        max_scrolls
            最多滚动多少次（每次滚到底触发一次懒加载）。
        session
            browser session 名；缺省自动生成（每次调用独立，避免串扰）。
        skip_open
            True 时不重新打开页面，沿用已有 session（洞察同访加采）。
            创作路径默认 False，行为不变。
        stall_rounds
            连续多少轮评论数不增长就判定到底。默认 2（创作路径行为不变）；
            洞察路径传更大的值，因为懒加载一批评论约需 2~3 秒，
            1 秒等待下容易把「还在加载」误判成「已到底」。
        window_mode
            打开页面时的窗口模式（``background`` | ``foreground``）。
            默认 ``background``，创作路径行为不变。
            实测：后台标签页会被浏览器节流，评论区懒加载不触发（滚动无效、
            只拿到首屏 20 条）；``foreground`` 下可正常加载到 limit。
            洞察路径传 ``foreground``。

        返回
        ----
        ``AdapterCommentsResult``，``comments`` 为 ``{author, text, like}`` 字典列表。
        失败时 ``success=False`` 且 ``error`` 有值（不抛异常）。
        """
        t0 = time.perf_counter()
        # ⚠️ 自建临时 session 必须在本函数所有出口释放（成功/失败/取消），
        # 否则标签页租约泄漏累积会导致后续 browser open 超时。
        # 调用方传入的显式 session（洞察路径）由调用方管理，这里不关。
        owns_session = not session and not skip_open
        sid = session or f"xhs_cmt_{int(t0 * 1000) % 100000000}"
        try:
            if not skip_open:
                await self._browser_json(
                    ["browser", "open", note_ref, "--session", sid,
                     "--window", window_mode],
                    timeout_sec=90.0,
                )
                await self._browser_json(
                    ["browser", "wait", "time", "4", "--session", sid],
                    timeout_sec=60.0,
                )

            count = 0
            stalled = 0
            for _ in range(max(0, int(max_scrolls))):
                raw = await self._browser_json(
                    ["browser", "eval", self._SCROLL_JS_STEP, "--session", sid],
                    timeout_sec=60.0,
                )
                if raw == "no-scroller":
                    break
                await asyncio.sleep(max(0.0, float(per_scroll_wait_sec)))
                raw_count = await self._browser_json(
                    ["browser", "eval", self._SCROLL_JS_COUNT, "--session", sid],
                    timeout_sec=60.0,
                )
                try:
                    new_count = int(raw_count)
                except (TypeError, ValueError):
                    new_count = count
                if new_count <= count:
                    stalled += 1
                    # 连续 stall_rounds 次没有增长 → 已到底
                    if stalled >= max(1, int(stall_rounds)):
                        break
                else:
                    stalled = 0
                    count = new_count
                if count >= limit:
                    break

            raw_items = await self._browser_json(
                ["browser", "eval", self._SCROLL_JS_EXTRACT, "--session", sid],
                timeout_sec=90.0,
            )
            items: List[Dict[str, Any]] = []
            if isinstance(raw_items, str):
                try:
                    parsed = json.loads(raw_items)
                except json.JSONDecodeError:
                    parsed = []
                if isinstance(parsed, list):
                    items = [x for x in parsed if isinstance(x, dict)]
            elif isinstance(raw_items, list):
                items = [x for x in raw_items if isinstance(x, dict)]

            comments = [
                {
                    "text": str(x.get("text") or "").strip(),
                    "author": str(x.get("author") or "").strip(),
                    "likes": x.get("like") or "",
                }
                for x in items
            ]
            # 去重 + 丢弃空正文（保留有内容的）
            seen = set()
            out: List[Dict[str, Any]] = []
            for c in comments:
                txt = c["text"]
                if not txt:
                    continue
                key = (c["author"], txt)
                if key in seen:
                    continue
                seen.add(key)
                out.append(c)
                if len(out) >= limit:
                    break

            return AdapterCommentsResult(
                backend=self.name,
                note_ref=note_ref,
                comments=out,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=True,
            )
        except Exception as e:
            return AdapterCommentsResult(
                backend=self.name,
                note_ref=note_ref,
                comments=[],
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=False,
                error=str(e),
            )
        finally:
            # 只释放本函数自建的临时 session；调用方传入的显式
            # session（洞察路径）由调用方在单篇生命周期结束时释放。
            if owns_session:
                await self.close_session(sid)

    async def aclose(self) -> None:
        return None
