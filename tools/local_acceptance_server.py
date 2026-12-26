# -*- coding: utf-8 -*-
"""本地验收用服务（临时脚本，**不属于产品代码**）。

## 用途

为「浏览器人工验证」提供一个**本地可控**的服务实例：

| 目标 | 做法 |
|---|---|
| 不触发真实小红书采集 | 把 `run_executor.XHSCrawler` 换成**本地固定测试数据**替身 |
| 不污染真实数据 | 会话 / run / preview / notes / handoff 目录指向 `data/tmp/local_acceptance/` |
| LLM 保持真实 | 不 stub LLM ⇒ 顺带验证**真实 LLM 效果** |

## ⚠️ 用法

```powershell
# 停掉原有的 8123 进程后，在项目根运行：
python tools/local_acceptance_server.py
```

⇒ 打开 `http://127.0.0.1:8123/static/insight_research.html`

## ⚠️ 为什么用替身采集器

`XHSCrawler` 会用 Playwright 打开真实小红书网页抓取 —— 在**人工验收**场景下
既慢（墙钟 300s+）又会真实消耗平台风控额度。
⇒ 这里替换**最底层**的采集器（与 `tests/test_module_c_p4_e2e_flow.py` 同一注入点），
其余（路由 / 预览消费 / 状态机 / 材料同步 / 报告编排）**全走真实代码**。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ── 1. 存储目录隔离到 data/tmp/local_acceptance/ ────────────────────────
TMP_ROOT = ROOT / "data" / "tmp" / "local_acceptance"
for sub in ("sessions", "runs", "previews", "notes", "handoffs"):
    (TMP_ROOT / sub).mkdir(parents=True, exist_ok=True)


def _redirect_storage() -> None:
    """把所有落盘目录指向临时目录（不污染 `data/raw/` 下的真实数据）。"""
    from app.services import note_bundle_store
    from app.services.research import handoff_store, preview_store, run_store, session_store

    session_store.SESSIONS_DIR = TMP_ROOT / "sessions"
    run_store.RUNS_DIR = TMP_ROOT / "runs"
    preview_store.PREVIEWS_DIR = TMP_ROOT / "previews"
    handoff_store.HANDOFFS_DIR = TMP_ROOT / "handoffs"
    note_bundle_store.NOTES_DIR = TMP_ROOT / "notes"


# ── 3. 本地测试数据（2 篇笔记，**不联网**）────────────────────────────────
_FIXTURE_NOTES = [
    {
        "note_id": "65a1b2c3d4e5f601",
        "title": "独居第三年的出租屋",
        "content": (
            "搬进这间出租屋的第一年，我以为最难的是钱。后来才发现，最难的是安静。"
            "楼下每晚十点准时装修，我连电话都听不清。"
        ),
        "author": "小林",
        "comments": [
            "固定做饭时间之后，我的作息反而变规律了。",
            "隔音真的是大问题，我买过隔音棉，但只能挡住一部分。",
        ],
        "likes": 120,
        "collects": 30,
        "comments_count": 2,
    },
    {
        "note_id": "65a1b2c3d4e5f602",
        "title": "生病那两天没人问",
        "content": (
            "发烧到三十九度那天，我一个人躺在出租屋，第一次认真想过要不要回老家。"
        ),
        "author": "阿远",
        "comments": [
            "独居生病最怕的是没人知道，我后来让同事知道我住哪。",
        ],
        "likes": 80,
        "collects": 12,
        "comments_count": 1,
    },
]


def _install_fake_crawler() -> None:
    """替换**最底层**的外网采集（`XHSCrawler`）—— 其余全走真实链路。"""

    class _LocalCrawler:
        def __init__(self, request, run_id=None, on_progress=None):
            self.request = request
            self.run_id = run_id
            self.on_progress = on_progress

        async def crawl(self):
            from app.models.schemas import NoteItem, SearchCrawlResponse
            from app.services.note_bundle_store import upsert_from_fetch

            items = []
            for n in _FIXTURE_NOTES:
                url = "https://www.xiaohongshu.com/explore/%s" % n["note_id"]
                upsert_from_fetch(
                    url=url,
                    title=n["title"],
                    raw_content=n["content"],
                    likes=n["likes"],
                    collects=n["collects"],
                    comments_count=n["comments_count"],
                    author=n["author"],
                    keyword_used=(self.request.keywords or ["测试"])[0],
                    comments=list(n["comments"]),
                    note_id=n["note_id"],
                    metrics_known=True,
                )
                items.append(
                    NoteItem(
                        title=n["title"],
                        content=n["content"],
                        likes=n["likes"],
                        favorites=n["collects"],
                        comments=n["comments_count"],
                        author=n["author"],
                        url=url,
                        keyword_used=(self.request.keywords or ["测试"])[0],
                    )
                )
            if self.on_progress is not None:
                self.on_progress(
                    "deep_fetch",
                    recalled=len(items),
                    preranked=len(items),
                    deep_fetched=len(items),
                )
            return SearchCrawlResponse(
                target_count=len(self.request.keywords or []),
                count=len(items),
                used_keywords=list(self.request.keywords or []),
                items=items,
                recalled=len(items),
                preranked=len(items),
                deep_fetched=len(items),
                effective_search_keywords=list(self.request.keywords or []),
                research_status="ok",
            )

    from app.services.research import run_executor

    run_executor.XHSCrawler = _LocalCrawler


def main() -> None:
    import uvicorn

    _redirect_storage()
    _install_fake_crawler()

    print("[local-acceptance] 存储目录：%s" % TMP_ROOT)
    print("[local-acceptance] 采集器：本地固定测试数据（不联网）")
    uvicorn.run("app.main:app", host="127.0.0.1", port=8123, log_level="warning")


if __name__ == "__main__":
    main()
