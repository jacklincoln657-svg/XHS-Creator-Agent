"""
insight_mcp_server.py
只读 MCP Server：把已有社区洞察 HTTP API 暴露给 Cursor / Claude 等客户端。

工具（只读）：
  - ping_insight_api        → 检查本机 FastAPI 是否可达
  - list_insight_sessions   → GET /research-sessions/insight-history
  - get_insight_report      → GET /research-sessions/{id}/research-report
  - get_insight_progress    → GET /research-sessions/{id}/insight-progress

不创建会话、不采集、不跑研究。需本机 FastAPI 已启动（默认 http://127.0.0.1:8000）。

环境变量：
  XHS_API_BASE   FastAPI 根地址，默认 http://127.0.0.1:8000

运行（通常由 MCP 客户端用 stdio 拉起）：
  python insight_mcp_server.py

Cursor 配置示例见 INSIGHT_MCP.md。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import httpx
from mcp.server.mcpserver import MCPServer

DEFAULT_API_BASE = "http://127.0.0.1:8000"
GOAL_SUMMARY_MAX = 48
API_DOWN_HINT = "请先在本机启动 FastAPI：python run.py（默认 http://127.0.0.1:8000）"


def api_base() -> str:
    return (os.environ.get("XHS_API_BASE") or DEFAULT_API_BASE).rstrip("/")


def short_goal(raw: Any, max_len: int = GOAL_SUMMARY_MAX) -> str:
    text = " ".join(str(raw or "").split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def api_unreachable(exc: BaseException) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "api_unreachable",
        "hint": API_DOWN_HINT,
        "api_base": api_base(),
        "detail": str(exc),
    }


async def api_get(
    path: str,
    *,
    params: Optional[dict[str, Any]] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Any:
    """GET JSON from the local FastAPI app. Raises httpx.HTTPStatusError on 4xx/5xx."""
    owns = client is None
    if owns:
        client = httpx.AsyncClient(base_url=api_base(), timeout=120.0)
    assert client is not None
    try:
        resp = await client.get(path, params=params or {})
        resp.raise_for_status()
        return resp.json()
    finally:
        if owns:
            await client.aclose()


def _enrich_session_row(row: Any) -> Any:
    if not isinstance(row, dict):
        return row
    out = dict(row)
    out["goal_summary"] = short_goal(out.get("user_goal_raw"))
    return out


# mcp>=2 将 FastMCP 重命名为 MCPServer；API 仍为 @mcp.tool() / mcp.run()
mcp = MCPServer(
    name="XHS Insight Read",
    instructions=(
        "XHS Creator Agent · 社区洞察只读工具。"
        "先 ping_insight_api 或确认本机已 python run.py。"
        "list_insight_sessions 默认只列已有报告的会话（goal_summary 为短标题）。"
        "get_insight_report 默认省略 evidence_items；需要证据时传 omit_evidence_items=false。"
        "不启动新研究、不采集。"
    ),
)


@mcp.tool()
async def ping_insight_api() -> dict:
    """
    检查本机 FastAPI 是否可达（只读健康检查，不改任何数据）。

    Returns:
        ok=true 表示可连上洞察 API；失败时带 hint（通常需先 python run.py）。
    """
    try:
        await api_get("/research-sessions/insight-history", params={"limit": 1})
    except httpx.HTTPStatusError as exc:
        return {
            "ok": False,
            "error": "http_error",
            "status_code": exc.response.status_code,
            "hint": API_DOWN_HINT,
            "api_base": api_base(),
        }
    except (httpx.TransportError, httpx.TimeoutException, OSError) as exc:
        return api_unreachable(exc)
    return {
        "ok": True,
        "api_base": api_base(),
        "hint": "FastAPI 可达；可继续 list_insight_sessions / get_insight_report",
    }


@mcp.tool()
async def list_insight_sessions(
    limit: int = 50,
    has_report_only: bool = True,
) -> dict:
    """
    列出本机已有的社区洞察（insight）研究会话摘要。

    默认只返回已有报告的会话（has_report_only=true），并附带短标题 goal_summary。
    若要看全部会话（含空会话），传 has_report_only=false。

    Args:
        limit: 最多返回条数（1–200）
        has_report_only: 默认 True，只保留 has_report=true 的会话

    Returns:
        sessions: 摘要列表（含 research_session_id、goal_summary、has_report 等）
        count: 条数
        api_base: 当前连接的 FastAPI 地址
    """
    lim = max(1, min(int(limit or 50), 200))
    # 筛选有报告时多取一批再截断，避免前 N 条全是空会话
    fetch_limit = 200 if has_report_only else lim
    try:
        data = await api_get(
            "/research-sessions/insight-history",
            params={"limit": fetch_limit},
        )
    except (httpx.TransportError, httpx.TimeoutException, OSError) as exc:
        return api_unreachable(exc)

    if not isinstance(data, list):
        return {
            "ok": False,
            "error": "unexpected_response",
            "api_base": api_base(),
            "raw": data,
        }

    rows = data
    if has_report_only:
        rows = [r for r in rows if isinstance(r, dict) and r.get("has_report")]
    rows = [_enrich_session_row(r) for r in rows[:lim]]
    return {
        "ok": True,
        "api_base": api_base(),
        "has_report_only": bool(has_report_only),
        "count": len(rows),
        "sessions": rows,
    }


@mcp.tool()
async def get_insight_report(
    session_id: str,
    run_id: str = "",
    omit_evidence_items: bool = True,
) -> dict:
    """
    按洞察会话 ID 读取研究报告视图（与网页 research-report 同源）。

    报告主键是 session_id（不是孤立的 report_run_id）。
    run_id 可选：仅校验该 run 属于本会话，不能用来切换到任意其它报告。

    Args:
        session_id: research_session_id（来自 list_insight_sessions）
        run_id: 可选；留空则使用会话当前报告归属
        omit_evidence_items: 默认 True，去掉各 theme 的 evidence_items 以缩小体积；
            需要核对证据时传 False

    Returns:
        与 GET .../research-report 相同的业务字段，并带 ok / api_base。
        available=false 时表示尚无可用报告（非错误）。
    """
    sid = (session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "session_id_required", "api_base": api_base()}

    params: dict[str, Any] = {}
    rid = (run_id or "").strip()
    if rid:
        params["run_id"] = rid

    try:
        data = await api_get(
            f"/research-sessions/{sid}/research-report",
            params=params or None,
        )
    except httpx.HTTPStatusError as exc:
        detail: Any
        try:
            detail = exc.response.json()
        except Exception:
            detail = exc.response.text
        return {
            "ok": False,
            "error": "http_error",
            "status_code": exc.response.status_code,
            "detail": detail,
            "api_base": api_base(),
            "session_id": sid,
        }
    except (httpx.TransportError, httpx.TimeoutException, OSError) as exc:
        return {**api_unreachable(exc), "session_id": sid}

    if not isinstance(data, dict):
        return {
            "ok": False,
            "error": "unexpected_response",
            "api_base": api_base(),
            "raw": data,
        }

    if omit_evidence_items and data.get("available") and isinstance(data.get("sections"), list):
        data = json.loads(json.dumps(data))  # deep copy via JSON
        for section in data["sections"]:
            if not isinstance(section, dict):
                continue
            for theme in section.get("themes") or []:
                if isinstance(theme, dict) and "evidence_items" in theme:
                    theme["evidence_items_omitted"] = True
                    theme["evidence_items"] = []

    out = {
        "ok": True,
        "api_base": api_base(),
        "omit_evidence_items": bool(omit_evidence_items),
        **data,
    }
    return out


@mcp.tool()
async def get_insight_progress(session_id: str) -> dict:
    """
    查询洞察会话的管道阶段进度（与网页 insight-progress 同源，只读）。

    Args:
        session_id: research_session_id

    Returns:
        run_id / stage_order / pipeline / artifacts；无 run 时字段可为空，仍 ok=True（与 HTTP 语义一致）。
    """
    sid = (session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "session_id_required", "api_base": api_base()}

    try:
        data = await api_get(f"/research-sessions/{sid}/insight-progress")
    except httpx.HTTPStatusError as exc:
        detail: Any
        try:
            detail = exc.response.json()
        except Exception:
            detail = exc.response.text
        return {
            "ok": False,
            "error": "http_error",
            "status_code": exc.response.status_code,
            "detail": detail,
            "api_base": api_base(),
            "session_id": sid,
        }
    except (httpx.TransportError, httpx.TimeoutException, OSError) as exc:
        return {**api_unreachable(exc), "session_id": sid}

    if not isinstance(data, dict):
        return {
            "ok": False,
            "error": "unexpected_response",
            "api_base": api_base(),
            "raw": data,
        }
    return {"ok": True, "api_base": api_base(), **data}


if __name__ == "__main__":
    mcp.run()
