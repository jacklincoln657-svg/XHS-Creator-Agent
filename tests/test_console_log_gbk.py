# -*- coding: utf-8 -*-
"""Windows GBK console must not crash on DeepRank / filter reject logs."""
from __future__ import annotations

import io
import sys
from contextlib import redirect_stdout

import pytest


def _print_deeprank_reject_lines(rejects: list[str]) -> None:
    """Mirror the production log path that crashed run a3572555… (U+2717 ✗)."""
    for r in rejects[:12]:
        print(f"  [FAIL] DeepRank[{r}]")


def _print_filter_reject(reason: str, preview: str) -> None:
    print(f"  [FAIL] 过滤[{reason}] {preview}")


def test_deeprank_reject_log_encodes_under_gbk():
    """Simulate Windows console encoding=gbk; logging must not raise UnicodeEncodeError."""
    from app.services.local_site_crawler_service import _console_print

    buf = io.BytesIO()
    gbk_out = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
    # Includes emoji that crashed reverify run cace961a… (U+1F496)
    rejects = [
        "缺少主题锚点:某标题含中文",
        "排除词:美妆带货:另一标题\U0001f496",
    ]
    with redirect_stdout(gbk_out):
        for r in rejects[:12]:
            _console_print(f"  [FAIL] DeepRank[{r}]")
        _console_print("  [FAIL] 过滤[缺少主题锚点] 职场新人测试标题")
    gbk_out.flush()
    raw = buf.getvalue()
    text = raw.decode("gbk")
    assert "[FAIL] DeepRank[" in text
    assert "缺少主题锚点" in text
    assert "\u2717" not in text


def test_console_print_survives_emoji_on_gbk_stdout():
    from app.services.local_site_crawler_service import _console_print

    buf = io.BytesIO()
    gbk_out = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
    with redirect_stdout(gbk_out):
        _console_print("  [FAIL] DeepRank[缺少主题锚点:标题\U0001f496心跳]")
    gbk_out.flush()
    # Must not raise; output is GBK with replacement for unencodable emoji
    _ = buf.getvalue().decode("gbk")


def test_source_deeprank_prints_are_ascii_safe():
    """Guard: crawler source must not print U+2717 (the proven crash char).

    阶段五 A3：三入口统一到 v7 后，DeepRank 的 `[FAIL] DeepRank[...]` 打印路径
    已从生产代码移除；**但本守卫的实质意图不变**：
    源码中不得再出现 GBK 无法编码的字符（U+2717 是已证实会崩的字符）。
    """
    from pathlib import Path

    src = Path("app/services/local_site_crawler_service.py").read_text(encoding="utf-8")
    # Executable print paths previously used ✗
    assert "\u2717" not in src
    # 仍需存在带「失败详情」的打印路径（承载标题等任意文本，须走 _console_print）
    assert "[FAIL]" in src


def test_production_print_path_via_module_snippet_under_gbk(monkeypatch, capsys):
    """
    Call the same format string pattern used after deeprank_select in hybrid path.
    Force stdout encoding attribute to gbk for libraries that check it; also write
    through a gbk TextIOWrapper to catch encode failures.
    """
    from app.services.local_site_crawler_service import _console_print

    rejects = ["话题词不匹配:测试\U0001f496"]
    buf = io.BytesIO()
    wrapper = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
    old = sys.stdout
    try:
        sys.stdout = wrapper
        for r in rejects[:12]:
            _console_print(f"  [FAIL] DeepRank[{r}]")
        wrapper.flush()
    finally:
        sys.stdout = old
        try:
            wrapper.detach()
        except Exception:
            pass
    assert "[FAIL] DeepRank[".encode("gbk") in buf.getvalue()
