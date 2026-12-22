"""
小红书爬取登录（Playwright 持久化配置目录）。

登录写入 data/raw/xhs_browser_profile/（user_data_dir），比单次 xhs_state.json 更耐用。
同时仍导出 xhs_state.json / xhs_cookies.json 作备份。

用法（务必在本项目目录 + 本项目 .venv）：

    cd xhs_content_agent-main\\xhs_content_agent-main
    .\\.venv\\Scripts\\Activate.ps1
    python save_xhs_login.py            # 日常号 → data/raw/xhs_browser_profile
    python save_xhs_login.py --test     # 测试号 → data/raw/xhs_browser_profile_test
                                        # 不读写日常目录，也不覆盖 xhs_state.json

然后：
  1. 等待弹出 Chromium 窗口
  2. 在窗口里登录小红书（日常号不加 --test；测试号加 --test）
  3. 确认已进入首页/发现页（已登录）
  4. 脚本检测到登录后会自动保存（终端可交互时也可按 Enter）
  5. 看到「登录态已保存」即可

不要用上一级目录的 venv311（没有 playwright）。
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os_chdir_done = False


def _ensure_cwd() -> None:
    global os_chdir_done
    if not os_chdir_done:
        import os

        os.chdir(ROOT)
        os_chdir_done = True


if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from playwright.async_api import async_playwright  # noqa: E402

from app.services.xhs_playwright import (  # noqa: E402
    PW_ARGS,
    PW_USER_AGENT,
    enable_test_profile_from_argv,
    export_login_snapshots,
    playwright_paths,
    reset_test_profile_dir,
)

XHS_URL = "https://www.xiaohongshu.com/explore"
LOGIN_WAIT_SEC = 15 * 60


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:
        return False


async def _has_login_cookie(context) -> bool:
    try:
        names = {c.get("name") for c in await context.cookies()}
    except Exception:
        return False
    return "web_session" in names or "webId" in names


async def _on_login_wall(page) -> bool:
    url = (page.url or "").lower()
    if "login" in url or "passport" in url:
        return True
    for sel in (
        "text=手机号登录",
        "text=验证码登录",
        ".qrcode-img",
        ".login-container",
        "[class*='login-container']",
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible(timeout=400):
                return True
        except Exception:
            continue
    return False


async def _drop_session(page, context) -> None:
    try:
        await context.clear_cookies()
    except Exception:
        pass
    try:
        await page.evaluate("() => { localStorage.clear(); sessionStorage.clear(); }")
    except Exception:
        pass
    try:
        await page.goto(XHS_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass


async def _looks_logged_in(page, context) -> bool:
    url = (page.url or "").lower()
    if "login" in url or "passport" in url:
        return False
    if not await _has_login_cookie(context):
        return False
    try:
        cards = await page.locator("section.note-item").count()
        feed = await page.locator("a[href*='/explore/']").count()
        if cards > 0 or feed >= 3:
            return True
    except Exception:
        pass
    return await _has_login_cookie(context)


async def wait_for_manual_login(page, context, *, require_fresh_login: bool) -> None:
    print()
    print(">>> 请用【新弹出的 Chromium】登录，不要用你平时的 Chrome。")
    if require_fresh_login:
        print(">>> 旧会话不会自动保存。请先确认是未登录/登录页，再登测试号。")
    else:
        print(">>> 登录成功进入首页后，脚本会自动保存（不必按 Enter）。")
    if _stdin_is_tty() and not require_fresh_login:
        print(">>> 已经登好时，也可以在本终端按 Enter 立刻保存。")

    enter_hit = asyncio.Event()

    def _wait_enter() -> None:
        try:
            input()
            enter_hit.set()
        except EOFError:
            return

    enter_task = None
    if _stdin_is_tty() and not require_fresh_login:
        enter_task = asyncio.get_event_loop().run_in_executor(None, _wait_enter)

    deadline = time.monotonic() + LOGIN_WAIT_SEC
    last_hint = 0.0
    seen_logged_out = False
    warned_old_session = False
    while time.monotonic() < deadline:
        if enter_hit.is_set():
            print("收到 Enter，开始保存。")
            break
        logged_in = await _looks_logged_in(page, context)
        on_wall = await _on_login_wall(page)
        if require_fresh_login:
            if on_wall:
                seen_logged_out = True
            elif logged_in and not seen_logged_out:
                if not warned_old_session:
                    print("这是自动带上的旧登录，已清掉。请在本窗口用测试号重新登录。", flush=True)
                    warned_old_session = True
                await _drop_session(page, context)
                continue
            elif logged_in and seen_logged_out:
                print("检测到测试号登录成功，开始保存。")
                break
        else:
            if not logged_in:
                seen_logged_out = True
            elif logged_in:
                print("检测到已登录，开始保存。")
                break
        now = time.monotonic()
        if now - last_hint >= 20:
            remain = int(deadline - now)
            print(f"…仍在等待登录（剩余约 {remain} 秒）", flush=True)
            last_hint = now
        await asyncio.sleep(2)
    else:
        raise TimeoutError("等待登录超时。请确认窗口里已经进入首页后再重试。")

    if enter_task is not None:
        enter_task.cancel()


async def main() -> None:
    _ensure_cwd()
    enable_test_profile_from_argv()
    fresh = "--fresh" in sys.argv
    if fresh and playwright_paths().name != "test":
        print("错误：--fresh 只能配合 --test 使用，以免清空日常号。")
        sys.exit(2)
    if fresh:
        reset_test_profile_dir()
        print("已清空测试浏览器目录（日常号未动）。")
    paths = playwright_paths()
    paths.profile_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    if paths.name == "test":
        print("小红书登录（测试号 · 独立浏览器目录）")
        print("隔离：不会读写 data/raw/xhs_browser_profile，也不会覆盖 xhs_state.json")
        if fresh:
            print("本次为全新空目录，不会带上旧登录。")
    else:
        print("小红书登录（爬取用 · 持久化浏览器配置）")
    print(f"项目目录: {ROOT}")
    print(f"配置名:   {paths.name}")
    print(f"主目录:   {paths.profile_dir.resolve()}")
    print(f"备份:     {paths.state_file.resolve()}")
    print()
    print("步骤：")
    print("  1. 即将弹出浏览器（会复用已有配置，若已登录可能无需再扫）")
    print("  2. 请在浏览器中登录小红书")
    print("  3. 登录成功进入首页后，脚本会自动保存")
    print("=" * 60)

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(paths.profile_dir.resolve()),
            headless=False,
            viewport={"width": 1440, "height": 900},
            user_agent=PW_USER_AGENT,
            args=PW_ARGS,
            locale="zh-CN",
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(XHS_URL, wait_until="domcontentloaded", timeout=60000)

        await wait_for_manual_login(page, context, require_fresh_login=fresh)

        await export_login_snapshots(context)
        await context.close()

    if not (paths.profile_dir / "Default").exists() and not paths.state_file.exists():
        print("错误：未写出登录配置，请重试。")
        sys.exit(1)

    print()
    print("登录态已保存：")
    print(f"  - 配置名: {paths.name}")
    print(f"  - 持久化目录: {paths.profile_dir.resolve()}")
    print(f"  - 备份 state: {paths.state_file.resolve()}")
    print(f"  - 备份 cookies: {paths.cookies_file.resolve()}")
    print()
    if paths.name == "test":
        print("下一步（测试采集，不碰日常号）：")
        print('  $env:XHS_BROWSER_PROFILE="test"')
        print("  python data/debug/probe_login.py --test")
        print("  python data/debug/probe_search.py --test")
        print("  工作台采集前先设同一环境变量再 python run.py")
    else:
        print("下一步：")
        print("  1. 另开终端：python run.py   （若服务已在跑可跳过）")
        print("  2. 登录态已保存，采集会自动带上；回首页用「开始创作」或「选题对齐」即可")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ModuleNotFoundError as e:
        print()
        print(f"缺少依赖: {e}")
        print("请确认已激活【本项目】虚拟环境后再运行：")
        print(r"  cd ...\xhs_content_agent-main\xhs_content_agent-main")
        print(r"  .\.venv\Scripts\Activate.ps1")
        print(r"  python save_xhs_login.py")
        sys.exit(1)
    except Exception as e:
        msg = str(e)
        if "Executable doesn't exist" in msg or "BrowserType.launch" in msg:
            print()
            print("Chromium 未安装或不在默认路径。请在本项目 .venv 中执行：")
            print(r"  .\.venv\Scripts\python.exe -m playwright install chromium")
            print("然后再运行: python save_xhs_login.py")
            sys.exit(1)
        raise
