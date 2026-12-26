r"""pytest 插件：阻断**真实外网**调用，让全量测试可跑完。

## 为什么需要它（阶段 3 全量跑测的实测发现）

`tests/test_direct_confirmed_topic.py` 等文件会调用
`run_direct_content_pipeline` → `build_writing_ammo` → `_attach_external_reference`
→ `external_research_service.run_external_research` → `external_web_client.web_search`
→ Tavily API（真实 HTTPS）。

⚠️ 该外研链路**不是**模块 C 改造引入的 —— git 基线（`5b61856`）的
`direct_writer_service.run_direct_content_pipeline` 已有
`enable_external_research: bool = True`（默认开），且
`writing_ammo.py` / `external_research_service.py` / `external_web_client.py`
**本次一行未改**。

⚠️ 后果：全量 pytest 会在真实 SSL 握手上**无限阻塞**（网络不通时）。

## 做法

monkeypatch `socket.socket.connect` / `socket.create_connection`
⇒ 任何**非本地** TCP 外连立即抛错 ⇒ 业务代码走既有降级分支。

⚠️ **本地 socket 不受影响** ⇒ `tests/test_creator_memory_ui_runtime.py` 等
   Playwright UI 测试（依赖 `127.0.0.1:8123`）照常工作。

## 用法

    $env:PYTHONPATH="."
    .\\.venv\\Scripts\\python.exe -m pytest -q -p no:cacheprovider -p tools.nonet_plugin

⚠️ **不是默认插件**（不改 `pytest.ini`）⇒ 需要显式 `-p nonet_plugin` 启用。
"""
import socket

import pytest

_REAL_CONNECT = socket.socket.connect
_REAL_CREATE = socket.create_connection


class ExternalNetworkBlocked(RuntimeError):
    """测试中尝试访问真实外网。"""


def _is_local(addr) -> bool:
    try:
        host = addr[0] if isinstance(addr, (tuple, list)) else str(addr)
    except Exception:  # noqa: BLE001
        return False
    return str(host) in ("127.0.0.1", "::1", "localhost", "0.0.0.0", "")


def _guarded_connect(self, address):
    if _is_local(address):
        return _REAL_CONNECT(self, address)
    raise ExternalNetworkBlocked("blocked external network in tests: %r" % (address,))


def _guarded_create_connection(address, *args, **kwargs):
    if _is_local(address):
        return _REAL_CREATE(address, *args, **kwargs)
    raise ExternalNetworkBlocked("blocked external network in tests: %r" % (address,))


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "create_connection", _guarded_create_connection)
    yield
