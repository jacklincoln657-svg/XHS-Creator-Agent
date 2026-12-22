"""自有账号 OpenCLI 薄适配：复用 OpenCLIRecallAdapter._run_json，不复制爬取逻辑。

深读/评论调用方必须传入 ``keep_fetch_note_url`` 保留后的 profile URL。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.services.research.adapters.opencli_adapter import (
    OpenCLICommandError,
    OpenCLIRecallAdapter,
    OpenCLISessionError,
    OpenCLITimeoutError,
    _parse_number,
    _pick,
    classify_opencli_error_message,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def metric_from_raw(
    name: str,
    raw: Any,
    *,
    source: str,
    read_at: str,
) -> Dict[str, Any]:
    """缺失 / '-' / 空 → presence=missing，value=None；绝不填 0 伪装。"""
    if raw is None:
        return {
            "name": name,
            "value": None,
            "value_raw": None,
            "source": source,
            "read_at": read_at,
            "presence": "missing",
        }
    text = str(raw).strip()
    if text in ("", "-", "—", "暂无", "暂不可用", "null", "None"):
        return {
            "name": name,
            "value": None,
            "value_raw": text or None,
            "source": source,
            "read_at": read_at,
            "presence": "unavailable" if text else "missing",
        }
    num = _parse_number(text)
    # 合法数值 0（如收藏 0）保留；无法解析则 missing
    if num is None and not re.fullmatch(r"0+", text.replace(",", "")):
        # 纯非数字文案
        if not re.search(r"\d", text):
            return {
                "name": name,
                "value": None,
                "value_raw": text,
                "source": source,
                "read_at": read_at,
                "presence": "unavailable",
            }
    return {
        "name": name,
        "value": float(num) if num is not None else None,
        "value_raw": text,
        "source": source,
        "read_at": read_at,
        "presence": "present" if num is not None else "unavailable",
    }


class OwnAccountOpenCLI:
    """可注入 adapter，便于单测 mock。"""

    def __init__(self, adapter: Optional[OpenCLIRecallAdapter] = None):
        self.adapter = adapter or OpenCLIRecallAdapter()

    async def aclose(self) -> None:
        closer = getattr(self.adapter, "aclose", None)
        if closer:
            await closer()

    async def _json(self, args: List[str], *, timeout_sec: float) -> Any:
        # --window foreground：与 P0 成功探测一致；adapter 会再追加 -f json
        cmd = [*args, "--window", "foreground"]
        return await self.adapter._run_json(cmd, timeout_sec=timeout_sec)

    async def whoami(self) -> Dict[str, Any]:
        data = await self._json(["xiaohongshu", "whoami"], timeout_sec=60)
        return data if isinstance(data, dict) else {"raw": data}

    async def list_public_notes(
        self,
        user_id: str,
        *,
        limit: int = 5,
        note_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """拉取主页公开作品列表。

        note_type 可选 "normal"（纯文字图文）/ "video"：
        opencli 的 `user` 命令不支持按类型过滤，故在本地按返回的 `type` 字段筛选。
        """
        data = await self._json(
            ["xiaohongshu", "user", str(user_id), "--limit", str(int(limit))],
            timeout_sec=90,
        )
        if isinstance(data, list):
            rows = [r for r in data if isinstance(r, dict)]
        elif isinstance(data, dict):
            rows = []
            for k in ("items", "notes", "data", "list"):
                if isinstance(data.get(k), list):
                    rows = [r for r in data[k] if isinstance(r, dict)]
                    break
        else:
            rows = []
        if note_type:
            want = str(note_type).strip().lower()
            rows = [r for r in rows if str(r.get("type") or "").strip().lower() == want]
        return rows

    async def list_creator_notes(self, *, limit: int = 5) -> List[Dict[str, Any]]:
        data = await self._json(
            ["xiaohongshu", "creator-notes", "--limit", str(int(limit))],
            timeout_sec=90,
        )
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        return []

    async def fetch_note(self, note_url: str) -> Dict[str, Any]:
        """返回统一结构；失败不抛（由调用方记 status）。"""
        try:
            data = await self._json(
                ["xiaohongshu", "note", note_url],
                timeout_sec=float(self.adapter.note_timeout_sec),
            )
            if isinstance(data, list) and data and isinstance(data[0], dict):
                if "field" in data[0] and "value" in data[0]:
                    data = {str(x.get("field")): x.get("value") for x in data}
            if not isinstance(data, dict):
                data = {}
            return {
                "success": True,
                "title": _pick(data, "title", "display_title") or "",
                "content": _pick(data, "content", "desc", "description", "body") or "",
                "author": _pick(data, "author", "nickname", "user"),
                "likes": _parse_number(_pick(data, "likes", "liked_count")),
                "collects": _parse_number(_pick(data, "collects", "favorites", "collect_count")),
                "comments": _parse_number(_pick(data, "comments", "comment_count")),
                "tags": _pick(data, "tags"),
                "raw": data,
                "error": None,
                "error_code": None,
            }
        except (OpenCLICommandError, OpenCLISessionError, OpenCLITimeoutError) as e:
            return {
                "success": False,
                "title": "",
                "content": "",
                "author": None,
                "likes": None,
                "collects": None,
                "comments": None,
                "tags": None,
                "raw": None,
                "error": str(e),
                "error_code": classify_opencli_error_message(str(e)),
            }
        except Exception as e:
            return {
                "success": False,
                "title": "",
                "content": "",
                "author": None,
                "likes": None,
                "collects": None,
                "comments": None,
                "tags": None,
                "raw": None,
                "error": str(e),
                "error_code": "command",
            }

    async def fetch_comments(
        self, note_url: str, *, limit: int = 20
    ) -> Dict[str, Any]:
        try:
            data = await self._json(
                [
                    "xiaohongshu",
                    "comments",
                    note_url,
                    "--limit",
                    str(int(limit)),
                ],
                timeout_sec=float(self.adapter.comment_timeout_sec),
            )
            rows: List[Any]
            if isinstance(data, list):
                rows = data
            elif isinstance(data, dict):
                rows = data.get("comments") or data.get("items") or data.get("data") or []
            else:
                rows = []
            comments = [r for r in rows if isinstance(r, dict)]
            return {
                "success": True,
                "comments": comments[: max(0, int(limit))],
                "error": None,
                "error_code": None,
            }
        except (OpenCLICommandError, OpenCLISessionError, OpenCLITimeoutError) as e:
            return {
                "success": False,
                "comments": [],
                "error": str(e),
                "error_code": classify_opencli_error_message(str(e)),
            }
        except Exception as e:
            return {
                "success": False,
                "comments": [],
                "error": str(e),
                "error_code": "command",
            }

    async def fetch_note_author(self, note_url: str) -> str:
        """只取笔记的作者昵称（用于回填账号名）。

        主页列表接口不返回昵称，只有单篇笔记接口才有。
        失败返回空串（**不抛异常**）—— 昵称是锦上添花，不该拖垮整条采集链路。
        """
        try:
            timeout = float(self.adapter.note_timeout_sec)
        except Exception:  # noqa: BLE001 —— 没有 adapter 就用默认超时
            timeout = 60.0
        try:
            data = await self._json(
                ["xiaohongshu", "note", note_url],
                timeout_sec=timeout,
            )
        except Exception:  # noqa: BLE001 —— 昵称取不到无所谓
            return ""
        if isinstance(data, list) and data and isinstance(data[0], dict):
            if "field" in data[0] and "value" in data[0]:
                data = {str(x.get("field")): x.get("value") for x in data}
        if isinstance(data, dict):
            for k in ("author", "nickname", "userName", "username"):
                v = data.get(k)
                if v and str(v).strip():
                    return str(v).strip()
            raw = data.get("raw")
            if isinstance(raw, dict):
                for k in ("author", "nickname"):
                    v = raw.get(k)
                    if v and str(v).strip():
                        return str(v).strip()
        return ""

    async def creator_note_detail(self, note_id: str) -> Dict[str, Any]:
        try:
            data = await self._json(
                ["xiaohongshu", "creator-note-detail", str(note_id)],
                timeout_sec=90,
            )
            rows = data if isinstance(data, list) else []
            return {"success": True, "rows": rows, "error": None}
        except Exception as e:
            return {"success": False, "rows": [], "error": str(e)}


def creator_list_metrics(row: Dict[str, Any], *, read_at: str) -> List[Dict[str, Any]]:
    mapping = (
        ("views", "views"),
        ("likes", "likes"),
        ("collects", "collects"),
        ("comments", "comments"),
    )
    out = []
    for name, key in mapping:
        out.append(
            metric_from_raw(
                name,
                row.get(key),
                source="creator_notes",
                read_at=read_at,
            )
        )
    return out


def public_list_metrics(row: Dict[str, Any], *, read_at: str) -> List[Dict[str, Any]]:
    likes = row.get("likes")
    if likes is None:
        likes = row.get("liked")
    return [
        metric_from_raw("likes", likes, source="public_homepage", read_at=read_at),
    ]


def parse_creator_detail_metrics(
    rows: List[Any], *, read_at: str
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    meta: Dict[str, Any] = {}
    metrics: List[Dict[str, Any]] = []
    name_map = {
        "曝光数": "impressions",
        "观看数": "views",
        "封面点击率": "cover_ctr",
        "平均观看时长": "avg_watch_duration",
        "涨粉数": "follower_delta",
        "点赞数": "likes",
        "评论数": "comments",
        "收藏数": "collects",
        "分享数": "shares",
    }
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        section = str(r.get("section") or "")
        metric = str(r.get("metric") or "")
        value = r.get("value")
        if section == "笔记信息":
            if metric in ("note_id", "title", "published_at"):
                meta[metric] = value
            continue
        eng = name_map.get(metric)
        if not eng:
            continue
        metrics.append(
            metric_from_raw(
                eng,
                value,
                source="creator_note_detail",
                read_at=read_at,
            )
        )
    return meta, metrics
