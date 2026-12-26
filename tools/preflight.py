# -*- coding: utf-8 -*-
"""采集前置检查 + 一键恢复（命令行入口）。

真正的检查逻辑在 ``app/services/research/crawl_preflight.py``：
洞察采集开跑前会自动调用同一份实现，这里只是手动执行的入口，
避免「脚本」和「运行时」两套逻辑漂移。

## 用法

    .venv\\Scripts\\python.exe tools\\preflight.py          # 只检查
    .venv\\Scripts\\python.exe tools\\preflight.py --fix    # 检查并在必要时启动 Chrome

退出码：0 = 一切就绪；1 = 有问题（未修或修不好）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.crawl_preflight import DEFAULT_MCP_PORT, run_preflight


def main() -> int:
    ap = argparse.ArgumentParser(description="采集前置检查（可选一键恢复）")
    ap.add_argument("--fix", action="store_true", help="必要时启动 Chrome 以恢复浏览器桥")
    args = ap.parse_args()

    res = run_preflight(fix=args.fix, mcp_port=DEFAULT_MCP_PORT)
    for line in res.lines:
        print(line)

    if res.ok:
        print("\n结果：全部就绪，可以开始采集。")
        return 0
    problems = sum((not res.bridge_ok, not res.mcp_ok, not res.opencli_found))
    print(f"\n结果：{problems} 项未就绪。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
