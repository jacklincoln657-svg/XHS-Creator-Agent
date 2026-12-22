import sys
import asyncio
import os
from pathlib import Path

# 无论从哪启动，工作目录都固定到本项目根（含 static / data）
ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 避免 Playwright 落到 Cursor 沙箱缓存路径找不到浏览器。
# Cursor 常会预先注入 PLAYWRIGHT_BROWSERS_PATH 指向 Temp\cursor-sandbox-cache\...，
# 该目录往往没有实际 chromium；本机安装一般在 %LOCALAPPDATA%\ms-playwright。
_ms_pw = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
_current_pw = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
_need_override = (
    _ms_pw.is_dir()
    and (
        not _current_pw
        or "cursor-sandbox-cache" in _current_pw.replace("/", "\\").lower()
        or not Path(_current_pw).is_dir()
    )
)
if _need_override:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_ms_pw)

# Windows：Playwright 需要 ProactorEventLoop 才能拉起浏览器子进程。
# reload=True 时子进程常落到不支持 subprocess 的 loop → NotImplementedError。
if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=8000,
        reload=not sys.platform.startswith("win"),
        loop="asyncio",
    )
