"""受控测试：确认 max_retries 是否放大总等待时间。

不读真实输入，只用一个极小超时，比较不同 max_retries 下的总耗时。
用法：
    .venv\\Scripts\\python.exe experiments\\b_retry_check.py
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


def main() -> None:
    llm = build_comment_llm(temperature=0.2)
    print(f"默认 max_retries={getattr(llm, 'max_retries', '未知')}")
    print(f"默认 timeout={getattr(llm, 'request_timeout', getattr(llm, 'timeout', '未知'))}")

    for retries in (0, 2):
        t0 = time.time()
        try:
            llm.bind(timeout=TEST_TIMEOUT, max_retries=retries).invoke(PROMPT, max_tokens=8)
            print(f"max_retries={retries}: 成功，耗时 {time.time() - t0:.1f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"max_retries={retries}: {type(exc).__name__}，总耗时 {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
