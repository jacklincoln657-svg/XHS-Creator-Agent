# -*- coding: utf-8 -*-
"""采集前置检查（OpenCLI 浏览器桥 / XHS MCP 端口）。

## 为什么要它

真实故障（已发生）：Chrome 未运行时，OpenCLI 浏览器桥连不上，整轮采集里
91 篇笔记**全部失败**，错误文本完全一致：

    opencli failed: Browser Bridge extension not connected

失败发生在采集中途，代价是整轮白跑。因此在洞察采集开始前先检查同一件事。

## 职责边界

- 只**检查**（以及可选的「启动 Chrome」这一种恢复），不改配置、不装扩展。
- 检查失败**不抛异常**：返回结果对象，由调用方决定记日志还是中止。
  （前置检查本身不能成为新的失败源。）
- 恢复失败时如实返回原因，不假装修好了。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

#: XHS MCP 服务端口（采集依赖它）。
DEFAULT_MCP_PORT = 18060

#: Chrome 的常见安装位置（仅在未配置 `CHROME_BINARY` 时作为兜底）。
CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)


@dataclass
class PreflightResult:
    """前置检查结果。"""

    bridge_ok: bool = False
    bridge_message: str = ""
    mcp_ok: bool = False
    opencli_found: bool = False
    fixed: bool = False
    #: 逐条人类可读的报告行（便于日志与 CLI 输出共用）。
    lines: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.bridge_ok and self.mcp_ok and self.opencli_found


def opencli_main_js() -> Optional[Path]:
    """定位 opencli 的 main.js。

    ⚠️ 配置优先：`OPENCLI_MAIN_JS`（见 `app/core/config.py`）。
    配置了但路径无效 ⇒ 返回 None 并由调用方报出明确原因（不静默换别的）。
    """
    from app.core.config import settings

    raw = str(settings.opencli_main_js or "").strip()
    if raw:
        p = Path(raw)
        if p.is_file():
            return p
        logger.warning(
            "配置的 OPENCLI_MAIN_JS 不存在：%s（请修正 .env 或删掉该项以使用自动查找）", raw
        )
        return None
    appdata = os.environ.get("APPDATA") or ""
    if not appdata:
        return None
    p = (
        Path(appdata) / "npm" / "node_modules" / "@jackwener" / "opencli"
        / "dist" / "src" / "main.js"
    )
    return p if p.is_file() else None


def _decode(raw: bytes) -> str:
    """宽松解码：中文 Windows 下 tasklist / node 的输出可能是 GBK。

    只关心其中的 ASCII 关键字（chrome.exe、JSON），因此多编码尝试 + 忽略错误足够。
    """
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def chrome_running() -> bool:
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
            capture_output=True, timeout=20,
        )
    except Exception:  # noqa: BLE001
        return False
    return "chrome.exe" in _decode(proc.stdout).lower()


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", int(port))) == 0


def node_binary() -> str:
    """Node 可执行文件。

    ⚠️ 配置优先：`NODE_BINARY`。配置了但路径无效 ⇒ 返回原值，调用会在
    subprocess 阶段明确失败（不静默换成 PATH 里的另一个 node）。
    """
    from app.core.config import settings

    raw = str(settings.node_binary or "").strip()
    if raw:
        if not Path(raw).is_file():
            logger.warning(
                "配置的 NODE_BINARY 不存在：%s（请修正 .env 或删掉该项以使用 PATH 中的 node）", raw
            )
        return raw
    return "node"


def bridge_connected() -> Tuple[bool, str]:
    """浏览器桥是否已连接（`opencli profile list`）。"""
    js = opencli_main_js()
    if js is None:
        return False, "找不到 opencli（npm 全局包未安装）"
    try:
        proc = subprocess.run(
            [node_binary(), str(js), "profile", "list"],
            capture_output=True, timeout=60,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"调用 opencli 失败：{exc}"
    stdout = _decode(proc.stdout)
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line).get("data") or {}
        except Exception:  # noqa: BLE001
            continue
        if any(p.get("connected") for p in (data.get("profiles") or [])):
            return True, "浏览器桥已连接"
        return False, "浏览器桥未连接（Chrome 未运行或扩展未启用）"
    return False, f"opencli 输出无法解析：{(_decode(proc.stderr) or stdout)[:200]}"


def start_chrome() -> bool:
    """启动 Chrome。

    ⚠️ 配置优先：`CHROME_BINARY`。配置了但路径无效 ⇒ 直接返回 False（不换别的），
    调用方会如实报「找不到 chrome.exe」，而不是悄悄启动另一个 Chrome。
    """
    from app.core.config import settings

    raw = str(settings.chrome_binary or "").strip()
    if raw:
        if not Path(raw).is_file():
            logger.warning(
                "配置的 CHROME_BINARY 不存在：%s（请修正 .env 或删掉该项以使用自动查找）", raw
            )
            return False
        candidates = (raw,)
    else:
        candidates = CHROME_CANDIDATES
    for cand in candidates:
        if Path(cand).is_file():
            subprocess.Popen(
                [cand], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
    return False


def run_preflight(
    *,
    fix: bool = False,
    mcp_port: int = DEFAULT_MCP_PORT,
    wait_sec: int = 60,
) -> PreflightResult:
    """执行前置检查；``fix=True`` 时在桥断开且 Chrome 未运行时启动 Chrome。

    ⚠️ 不抛异常：所有失败都落在返回值里。
    """
    res = PreflightResult()
    try:
        ok, msg = bridge_connected()
        if not ok and fix:
            if not chrome_running():
                res.lines.append("[恢复] Chrome 未运行，正在启动…")
                started = start_chrome()
                if not started:
                    res.lines.append("[恢复] 失败：找不到 chrome.exe")
            else:
                res.lines.append("[恢复] Chrome 已在运行，仍不连接 ⇒ 请检查扩展是否启用")
            deadline = time.monotonic() + max(0, int(wait_sec))
            while time.monotonic() < deadline:
                time.sleep(5)
                ok, msg = bridge_connected()
                if ok:
                    res.fixed = True
                    break
        res.bridge_ok = ok
        res.bridge_message = msg
    except Exception as exc:  # noqa: BLE001 - 前置检查不能成为新的失败源
        res.bridge_message = f"检查异常：{exc}"

    try:
        res.mcp_ok = port_open(mcp_port)
    except Exception:  # noqa: BLE001
        res.mcp_ok = False

    res.opencli_found = opencli_main_js() is not None

    res.lines.append(
        f"[检查] 浏览器桥：{res.bridge_message}" if res.bridge_ok
        else f"[失败] 浏览器桥：{res.bridge_message}"
    )
    res.lines.append(
        f"[检查] MCP 端口 {mcp_port}：可连接" if res.mcp_ok
        else f"[失败] MCP 端口 {mcp_port}：不可连接（采集服务未启动）"
    )
    if not res.opencli_found:
        res.lines.append("[失败] 找不到 opencli（npm 全局包未安装）")
    return res


__all__ = [
    "DEFAULT_MCP_PORT",
    "PreflightResult",
    "bridge_connected",
    "chrome_running",
    "node_binary",
    "opencli_main_js",
    "port_open",
    "run_preflight",
    "start_chrome",
]
