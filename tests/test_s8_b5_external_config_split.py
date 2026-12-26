# -*- coding: utf-8 -*-
"""S8 批次 5 · E2：外部研究配置分裂（死开关 + 两套 key 源）。

## 背景（2026-12-02 实测）

| 项 | 实测值 |
|---|---|
| `settings.tavily_api_key` | **空**（只读项目 `.env`） |
| `external_web_client.tavily_api_key()` | **`tvly-4CA8gY-…`**（读**父目录** `.env`） |
| `settings.external_research_enabled` | `False` |
| ⚠️ `external_research_enabled` 的**引用者** | **只有定义处** ⇒ **死开关** |
| ⚠️ `settings.tavily_api_key` 的**引用者** | **零** ⇒ 死字段 |

⇒ 后果：
1. **两套 key 源分裂** —— 运维看 `settings` 以为没配，实际在跑
2. **死开关** —— 运维设 `EXTERNAL_RESEARCH_ENABLED=false` 以为关了，**实际没关**

## 本文件锁住什么

1. `settings.tavily_api_key` **必须**反映权威来源（`external_web_client`）的值
2. `external_research_enabled` **必须**真的被读取（不再是死开关）
3. 显式关闭 ⇒ 外部研究**不跑**且**如实返回 `skipped`**（不调 LLM/联网）
4. 开启 ⇒ 行为与「接线前」一致
5. ⚠️ **不得**引入第二套开关 / 第二套 key 解析
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── 1. key 源统一 ───────────────────────────────────────────────────


def test_settings_tavily_key_matches_authoritative_source(monkeypatch):
    """🔴 核心回归：`settings.tavily_api_key` 必须等于权威来源的值。

    ⚠️ 权威来源 = `app.services.external_web_client.tavily_api_key()`
    （进程环境 → 项目 .env → **父目录** agent项目/.env）。
    """
    import app.core.config as config

    monkeypatch.setattr(
        "app.services.external_web_client.tavily_api_key", lambda: "tvly-TESTKEY"
    )
    config._sync_tavily_key()

    assert config.settings.tavily_api_key == "tvly-TESTKEY", (
        "settings 必须与权威 key 源一致（否则运维看到的是假状态）"
    )


def test_sync_is_called_on_import():
    """🔴 `_sync_tavily_key()` 必须在**模块导入时**真的被调用。

    ⚠️ 否则「函数存在但没人调」⇒ 仍是假状态（这正是本次要修的病根）。
    ⚠️ **必须在子进程里测** —— `importlib.reload()` 会**重新执行模块级调用**，
       ⇒ 会掩盖「启动时没调用」的缺陷。
    """
    import subprocess

    from app.services.external_web_client import tavily_configured

    if not tavily_configured():
        pytest.skip("权威源无 key ⇒ 无法验证同步效果")

    code = (
        "from app.core.config import settings;"
        "print(settings.tavily_api_key or '')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, f"子进程失败：{out.stderr[-500:]}"
    imported_value = (out.stdout or "").strip()
    assert imported_value, (
        "首次 import 后 settings.tavily_api_key 必须已同步（否则是假状态）"
    )

    # ⚠️ 权威源的值必须**一致**（不是随便有值就行）
    from app.services.external_web_client import tavily_api_key

    assert imported_value == tavily_api_key(), "同步后的值必须与权威源完全一致"


def test_settings_tavily_key_blank_when_source_blank(monkeypatch):
    """权威源为空 ⇒ `settings` 也不得留旧值（不能残留上一次的 key）。"""
    import app.core.config as config

    monkeypatch.setattr(
        "app.services.external_web_client.tavily_api_key", lambda: ""
    )
    config.settings.tavily_api_key = "tvly-STALE"
    config._sync_tavily_key()

    assert config.settings.tavily_api_key == "", "权威源为空时不得保留旧 key"


def test_settings_tavily_key_survives_import_error(monkeypatch):
    """权威源读取异常 ⇒ 不得让整个 app 启动失败（且不得清空已有值）。"""
    import app.core.config as config

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "app.services.external_web_client.tavily_api_key", boom
    )
    config.settings.tavily_api_key = "tvly-KEEP"
    # ⚠️ 不抛异常即通过
    config._sync_tavily_key()
    assert config.settings.tavily_api_key == "tvly-KEEP", (
        "权威源读失败时不得清空已有值"
    )


# ── 2. 总开关真的生效 ───────────────────────────────────────────────


def test_switch_is_not_dead_code():
    """🔴 `external_research_enabled` 必须**真的被读取**（不再是死开关）。"""
    import app.services.research.external_research_session as ers

    src = Path(ers.__file__).read_text(encoding="utf-8")
    assert "external_research_enabled" in src
    # ⚠️ 必须在编排函数里被调用（不是只在 __all__ 里出现）
    fn = src[src.index("def assess_and_run_for_session"):]
    fn = fn[: fn.index("\ndef ") if "\ndef " in fn else len(fn)]
    assert "external_research_enabled()" in fn, (
        "assess_and_run_for_session 必须检查总开关"
    )


def test_disabled_switch_skips_without_calling_llm(monkeypatch):
    """显式关闭 ⇒ **不调 LLM/联网**，且**如实返回 `skipped`**。"""
    import app.services.research.external_research_session as ers

    monkeypatch.setattr(ers, "external_research_enabled", lambda: False)

    called = {"n": 0}

    def boom(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("关闭时不得调用 LLM")

    monkeypatch.setattr(ers, "assess_research_need", boom)
    monkeypatch.setattr(ers, "generate_claims", boom)

    out = ers.assess_and_run_for_session(
        {"research_brief": {"subject": "红楼梦"}}, force=True
    )
    assert called["n"] == 0, "关闭时不得调 LLM"
    assert out["external_research_status"] == "skipped"
    assert out["external_research_error"] == "disabled_by_config"


def test_enabled_switch_runs_normally(monkeypatch):
    """开启 ⇒ 行为与「接线前」一致（**不因接线而改变**）。"""
    import app.services.research.external_research_session as ers

    monkeypatch.setattr(ers, "external_research_enabled", lambda: True)

    # ⚠️ 用一个「评估为 SKIP」的最小桩 ⇒ 断言走到了「评估」这一步
    seen = {"n": 0}

    class _SkipAssessment:
        ok = True
        decision = "skip"
        model_dump = lambda self, mode="json": {"decision": "skip"}

    def fake_assess(*args, **kwargs):
        seen["n"] += 1
        return _SkipAssessment()

    monkeypatch.setattr(ers, "assess_research_need", fake_assess)

    out = ers.assess_and_run_for_session(
        {"research_brief": {"subject": "红楼梦"}}, force=True
    )
    assert seen["n"] == 1, "开启时必须真的走评估流程"
    # ⚠️ 评估为 skip ⇒ 走 SKIP 分支（**不是** disabled 分支）
    assert out["external_research_status"] == "skipped"
    assert out.get("external_research_error") != "disabled_by_config", (
        "开启时的 skip 必须来自评估，不得来自总开关"
    )


def test_switch_default_keeps_previous_behavior():
    """⚠️ 默认值必须是 **True**（保持「接线前」的实际行为：外部研究一直在跑）。

    ⚠️ 若默认 False ⇒ 接线会把外部研究**整体关掉** ⇒ 破坏现有功能。
    """
    from app.core.config import Settings

    assert Settings().external_research_enabled is True


# ── 3. 不得引入第二套机制 ──────────────────────────────────────────


def test_no_second_env_parser_in_config():
    """⚠️ `config.py` 不得自己再解析一遍 `.env`（避免再分裂出第二套 key 源）。"""
    src = (ROOT / "app" / "core" / "config.py").read_text(encoding="utf-8")
    # ⚠️ 不得出现手写的 .env 行解析
    assert "read_text(" not in src or ".env" not in src, (
        "config.py 不得自己解析 .env（必须委托 external_web_client）"
    )
    assert "env_file" in src, "pydantic 的 env_file 仍保留（其它配置项需要）"


def test_single_switch_helper_exists():
    """⚠️ 开关判定必须是**唯一入口**（不得散落多处各判一次）。"""
    import app.services.research.external_research_session as ers

    assert hasattr(ers, "external_research_enabled")
    # ⚠️ 编排里必须调用**这个函数**，而不是直接读 settings
    #    ⚠️ 判定时**忽略注释与 docstring**（否则文档里提到 settings 也会误判）
    src = Path(ers.__file__).read_text(encoding="utf-8")
    fn = src[src.index("def assess_and_run_for_session"):]
    fn = fn[: fn.index("\ndef ") if "\ndef " in fn else len(fn)]
    code_only = "\n".join(
        line for line in fn.splitlines() if not line.strip().startswith("#")
    )
    # ⚠️ 去掉 docstring 段
    code_only = re.sub(r'"""[\s\S]*?"""', "", code_only)
    assert "settings.external_research_enabled" not in code_only, (
        "编排里必须走唯一判定入口，不得直接读 settings"
    )
