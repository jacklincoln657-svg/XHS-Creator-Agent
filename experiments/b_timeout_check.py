"""受控测试：确认请求超时与重试配置是否真正生效。

不读 225 条真实输入，只用一句极短 Prompt，并故意给一个极小的超时值，
观察调用是否在预期时间内抛错而不是一直挂住。
用法：
    .venv\\Scripts\\python.exe experiments\\b_timeout_check.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.comment.comment_analyzer import build_comment_llm  # noqa: E402

PROMPT = "只回复两个字：收到"
TEST_TIMEOUT = 0.01


def run(label: str, call) -> None:
    t0 = time.time()
    try:
        call()
        print(f"{label}: 成功返回，耗时 {time.time() - t0:.1f}s（超时未触发）")
    except Exception as exc:  # noqa: BLE001 - 受控测试，打印类型即可
        print(f"{label}: 抛出 {type(exc).__name__}，耗时 {time.time() - t0:.1f}s")


def main() -> None:
    llm = build_comment_llm(temperature=0.2)

    # 1) 现状：bind(timeout=...) 是否影响请求
    run(
        "bind(timeout=0.01)",
        lambda: llm.bind(timeout=TEST_TIMEOUT).invoke(PROMPT, max_tokens=8),
    )

    # 2) 调用级参数：invoke(timeout=...)
    run(
        "invoke(timeout=0.01)",
        lambda: llm.invoke(PROMPT, max_tokens=8, timeout=TEST_TIMEOUT),
    )

    # 3) 对照：不设超时
    run("无超时参数", lambda: llm.invoke(PROMPT, max_tokens=8))


if __name__ == "__main__":
    main()
