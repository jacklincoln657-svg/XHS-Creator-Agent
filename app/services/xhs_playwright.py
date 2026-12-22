"""
小红书 Playwright 会话：固定 user_data_dir 持久化（参考 MCP2.0 做法）。

比单次 storage_state 更耐用：Cookie / LocalStorage 写回同一 Chromium 配置目录，
减少反复跑 save_xhs_login.py。仍兼容旧的 data/raw/xhs_state.json 作为一次性回退。

测试号隔离：XHS_BROWSER_PROFILE=test 或登录脚本 --test，使用
data/raw/xhs_browser_profile_test/ 以及独立的 state/cookies 备份。
不传该开关时行为与原来完全相同，不会读写测试目录，也不会把测试登录写回日常号。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from playwright.async_api import Browser, BrowserContext, Playwright

# 相对项目 cwd（run.py / save_xhs_login 会 chdir 到项目根）
BROWSER_PROFILE_DIR = Path("data/raw/xhs_browser_profile")
STATE_FILE = Path("data/raw/xhs_state.json")
COOKIES_FILE = Path("data/raw/xhs_cookies.json")

BROWSER_PROFILE_TEST_DIR = Path("data/raw/xhs_browser_profile_test")
STATE_FILE_TEST = Path("data/raw/xhs_state_test.json")
COOKIES_FILE_TEST = Path("data/raw/xhs_cookies_test.json")

ENV_PROFILE = "XHS_BROWSER_PROFILE"
PW_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
PW_ARGS = ["--disable-blink-features=AutomationControlled"]


@dataclass(frozen=True)
class PlaywrightPaths:
    name: str
    profile_dir: Path
    state_file: Path
    cookies_file: Path
    allow_storage_state_fallback: bool


def resolve_playwright_paths(name: Optional[str] = None) -> PlaywrightPaths:
    """default = 日常号；test = 独立测试目录。其它值报错，避免写到未知路径。"""
    raw = (name if name is not None else os.environ.get(ENV_PROFILE, "")).strip().lower()
    if raw in ("", "default", "prod", "production"):
        return PlaywrightPaths(
            name="default",
            profile_dir=BROWSER_PROFILE_DIR,
            state_file=STATE_FILE,
            cookies_file=COOKIES_FILE,
            allow_storage_state_fallback=True,
        )
    if raw in ("test", "testing"):
        return PlaywrightPaths(
            name="test",
            profile_dir=BROWSER_PROFILE_TEST_DIR,
            state_file=STATE_FILE_TEST,
            cookies_file=COOKIES_FILE_TEST,
            allow_storage_state_fallback=False,
        )
    raise ValueError(
        f"{ENV_PROFILE} 只支持 default 或 test，收到: {raw!r}"
    )


def playwright_paths() -> PlaywrightPaths:
    return resolve_playwright_paths()


def enable_test_profile_from_argv(argv: Optional[list[str]] = None) -> list[str]:
    """脚本侧 --test：只改环境变量，不拷贝日常 cookie。"""
    import sys

    src = list(sys.argv if argv is None else argv)
    if "--test" not in src:
        return src
    os.environ[ENV_PROFILE] = "test"
    return [a for a in src if a != "--test"]


def reset_test_profile_dir() -> PlaywrightPaths:
    """清空测试浏览器目录和测试备份。禁止动日常号目录。"""
    paths = resolve_playwright_paths("test")
    prod = resolve_playwright_paths("default")
    if paths.profile_dir.resolve() == prod.profile_dir.resolve():
        raise RuntimeError("拒绝重置：测试目录与日常目录相同")
    if paths.profile_dir.name != BROWSER_PROFILE_TEST_DIR.name:
        raise RuntimeError(f"拒绝重置未知目录: {paths.profile_dir}")
    if paths.profile_dir.exists():
        shutil.rmtree(paths.profile_dir)
    for extra in (paths.state_file, paths.cookies_file):
        if extra.exists():
            extra.unlink()
    paths.profile_dir.mkdir(parents=True, exist_ok=True)
    return paths


@dataclass
class XhsBrowserSession:
    context: BrowserContext
    mode: str  # "persistent" | "storage_state"
    browser: Optional[Browser] = None  # 仅 storage_state 模式有独立 browser
    paths: Optional[PlaywrightPaths] = None

    async def close(self) -> None:
        try:
            await self.context.close()
        finally:
            if self.browser is not None:
                try:
                    await self.browser.close()
                except Exception:
                    pass


def profile_ready() -> bool:
    """是否具备可启动的 Playwright 登录材料。"""
    paths = playwright_paths()
    if (paths.profile_dir / "Default").is_dir():
        return True
    if paths.allow_storage_state_fallback and paths.state_file.is_file():
        return True
    return False


def login_hint() -> str:
    paths = playwright_paths()
    if paths.name == "test":
        return (
            "请先运行 python save_xhs_login.py --test（会写入测试目录 "
            f"{paths.profile_dir.as_posix()}，不碰日常号）。"
        )
    return (
        "请先运行 python save_xhs_login.py（会写入持久化目录 "
        f"{paths.profile_dir.as_posix()}）。"
    )


async def open_xhs_context(
    playwright: Playwright,
    *,
    headless: bool,
) -> XhsBrowserSession:
    """
    优先 launch_persistent_context；若尚无 profile 但有旧 xhs_state.json，则回退 storage_state。
    测试目录不会回退到日常号的 xhs_state.json。
    """
    paths = playwright_paths()
    paths.profile_dir.mkdir(parents=True, exist_ok=True)
    default_dir = paths.profile_dir / "Default"
    # 仅当已有 Chromium Default 配置时走持久化；空目录不算
    has_persistent = default_dir.is_dir()

    if has_persistent:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(paths.profile_dir.resolve()),
            headless=headless,
            viewport={"width": 1440, "height": 900},
            user_agent=PW_USER_AGENT,
            args=PW_ARGS,
            locale="zh-CN",
        )
        return XhsBrowserSession(context=context, mode="persistent", paths=paths)

    if paths.allow_storage_state_fallback and paths.state_file.is_file():
        print(
            f"[XHS] 未找到持久化 profile，回退旧登录文件 {paths.state_file}；"
            "建议重新运行 save_xhs_login.py 迁移到 user_data_dir。"
        )
        browser = await playwright.chromium.launch(
            headless=headless,
            args=PW_ARGS,
        )
        context = await browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=PW_USER_AGENT,
            storage_state=str(paths.state_file),
            locale="zh-CN",
        )
        return XhsBrowserSession(
            context=context, mode="storage_state", browser=browser, paths=paths
        )

    raise RuntimeError(
        f"未找到 Playwright 登录态（{paths.profile_dir} 或 {paths.state_file}）。"
        + login_hint()
    )


async def export_login_snapshots(context: BrowserContext) -> None:
    """登录或采集成功后导出备份，便于排查。测试 profile 只写 *_test 文件。"""
    paths = playwright_paths()
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    await context.storage_state(path=str(paths.state_file))
    try:
        import json

        cookies = await context.cookies()
        paths.cookies_file.write_text(
            json.dumps(cookies, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass
