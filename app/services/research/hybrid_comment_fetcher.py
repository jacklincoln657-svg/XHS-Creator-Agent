"""Hybrid 入口的**筛选后**评论采集（阶段三第 6 项）。

定位
----
正文采集走纯 Playwright（``hybrid_body_fetcher``），**不**采集评论。
本模块负责在**筛选完成之后**，对最终入选的材料补采评论：

    Recall + Round-robin
      → Playwright 正文 + 三项互动
      → 当前 DeepRank 筛选（阶段四替换为 v7 相关性筛选）
      → 【本模块】对入选材料补采评论（最多 N 篇，默认 6）
      → 原有 SearchCrawlResponse.items

设计约束（用户明确要求）
------------------------
1. **评论采集失败绝不影响正文材料入选**：失败只记录观测，已入选笔记一律保留。
2. **不能只写 Bundle 而不更新本次返回的 NoteItem**：本模块同时
   - 把评论原文合并进 ``NoteBundle.comments_raw``（不覆盖、不清空已有）；
   - 把 ``NoteItem.comments`` 计数同步更新（单调递增，不变小）。
   评论原文经 ``NoteBundle.comments_raw`` 到达 Writer（``sample_cards`` 读取），
   计数经 ``NoteItem.comments`` 到达下游——两条路径都覆盖到。
3. **预算不扩大**：``max_reads`` 硬上限，默认 6（与 ``standard`` 档
   ``max_comment_reads=6`` 一致）。
4. **已有评论不重复覆盖或清空**：合并去重。
5. **不改其它入口**：本模块只被 ``_crawl_hybrid`` 调用。

工具
----
OpenCLI ``fetch_comments``（独立子命令，不需要重新获取笔记详情）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from app.models.schemas import NoteItem
from app.services.note_bundle_store import extract_note_id, merge_comments


@dataclass
class CommentFetchStats:
    """评论采集观测（写入爬虫的 progress / response 观测字段）。"""

    candidates: int = 0          # 参与评论采集的候选数（入选材料数）
    attempted: int = 0           # 实际发起请求数（受 max_reads 限制）
    ok: int = 0                 # 成功拿到评论的篇数
    failed: int = 0             # 采集失败的篇数（不影响入选）
    empty: int = 0              # 成功但评论为空的篇数
    merged: int = 0             # 新评论被合并进 Bundle 的篇数
    new_comments: int = 0       # 合并进来的评论文本总条数
    skipped_budget: int = 0     # 因预算上限未采集的篇数
    skipped_by_guard: int = 0   # 因会话级失败（风控/会话失效）未继续采集的篇数（A6-10）
    session_guard: bool = False  # 会话失效，已停止剩余采集
    elapsed_sec: float = 0.0
    per_note: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidates": self.candidates,
            "attempted": self.attempted,
            "ok": self.ok,
            "failed": self.failed,
            "empty": self.empty,
            "merged": self.merged,
            "new_comments": self.new_comments,
            "skipped_budget": self.skipped_budget,
            "skipped_by_guard": self.skipped_by_guard,
            "session_guard": self.session_guard,
            "elapsed_sec": round(self.elapsed_sec, 2),
            # 逐篇明细（阶段六 A6-10 修正）：
            # 此前 to_dict() 漏掉 per_note，导致 result.json 里只剩 failed=6
            # 这类聚合计数，**看不到失败原因**（超时 / 风控 / token 过期），
            # 排查必须重跑一次才能定位。此处补齐，使失败可离线诊断。
            "per_note": list(self.per_note),
        }


def _comment_text_of(row: Any) -> str:
    """从 OpenCLI 评论行里取文本（兼容 str / dict / 对象）。"""
    if isinstance(row, str):
        return row.strip()
    if isinstance(row, dict):
        for k in ("text", "content", "comment"):
            v = row.get(k)
            if v:
                return str(v).strip()
        return ""
    for attr in ("text", "content", "comment"):
        v = getattr(row, attr, None)
        if v:
            return str(v).strip()
    return ""


class HybridCommentFetcher:
    """对已入选材料补采评论（OpenCLI fetch_comments）。

    参数
    ----
    max_reads: 最多采集多少篇的评论（硬上限；standard 档 = 20，见 budget.py）
    limit_per_note: 每篇最多取多少条评论原文（默认 100，**顶层评论**）
    use_scrolled: 是否用**滚动加载**通道（默认 True）
        一次性调用只能拿到首屏约 10~20 条；滚动 `.note-scroller` 可拿 100+ 条。
        滚动失败时**自动回落**到一次性调用（宁可少拿，不能一条都拿不到）。
    max_scrolls: 滚动加载最多滚动多少次（默认 20）
    with_replies: 是否包含楼中楼回复（默认 False）
        实测带楼中楼可拿 120 条，但内容多为「拉我一下」「私你」这类边角料，
        用户明确表示不需要 → 默认关闭。
    sleep_sec: 每篇之间的间隔（默认 0，用于测试可设 0）
    """

    def __init__(
        self,
        *,
        max_reads: int = 6,
        limit_per_note: int = 100,
        use_scrolled: bool = True,
        max_scrolls: int = 20,
        with_replies: bool = False,
        sleep_sec: float = 0.0,
        backend: str = "opencli",
    ) -> None:
        self.max_reads = max(0, int(max_reads))
        self.limit_per_note = max(1, int(limit_per_note))
        self.use_scrolled = bool(use_scrolled)
        self.max_scrolls = max(0, int(max_scrolls))
        self.with_replies = bool(with_replies)
        self.sleep_sec = max(0.0, float(sleep_sec))
        self.backend = backend
        self.stats = CommentFetchStats()

    # ── 内部：创建适配器 ────────────────────────────────────────────
    def _make_adapter(self):
        from app.services.research.adapters.factory import create_recall_adapter

        return create_recall_adapter(self.backend)

    # ── 内部：判断是否为会话失效 ────────────────────────────────────
    @staticmethod
    def _is_session_failure(error: Any) -> bool:
        """会话级失败：命中即停止剩余采集。

        阶段六 A6-10：除登录/会话失效外，**平台风控与签名失效**同样属于
        「当前 session / 当前签名整体不可用」—— 一次触发后同 session 后续请求
        会连坐失败。此前未识别，导致风控后仍逐篇等满 40s 超时
        （standard 档 6 篇 × 40s = 白等 240s）。
        """
        if not error:
            return False
        try:
            from app.services.research.adapters.opencli_adapter import (
                is_session_failure,
            )

            if bool(is_session_failure(str(error))):
                return True
        except Exception:
            pass
        text = str(error).lower()
        return any(
            k in text
            for k in (
                "login",
                "session",
                "未登录",
                "cookie",
                "unauthorized",
                "401",
                # 风控 / 限流 / 签名失效
                "security block",
                "risk control",
                "risk_control",
                "blocked by risk",
                "风控",
                "requires a full signed url",
                "signed url",
                "captcha",
                "验证码",
                "too many requests",
                "rate limit",
                "访问频繁",
            )
        )

    # ── 内部：标记因会话级失败而未采集的剩余篇数 ────────────────────
    @staticmethod
    def _mark_remaining_skipped(
        stats: "CommentFetchStats",
        targets: Sequence[NoteItem],
        current_idx: int,
        reason: str,
    ) -> None:
        """风控 / 会话失效中断后，把**未尝试**的剩余篇数显式记账。

        阶段六 A6-10 修正：此前 break 出去后剩余篇数**无人记录**，
        观测里只看到 failed=1，却不知道实际还有几篇没采 ——
        容易误读为「只采了 1 篇」。此处补齐 skipped_by_guard 计数。
        """
        remaining = max(0, len(targets) - (current_idx + 1))
        if remaining <= 0:
            return
        stats.skipped_by_guard = remaining
        for j in range(current_idx + 1, len(targets)):
            note = targets[j]
            stats.per_note.append(
                {
                    "index": j,
                    "url": (note.url or "")[:200],
                    "ok": False,
                    "skipped": True,
                    "error": reason,
                }
            )

    # ── 主流程 ──────────────────────────────────────────────────────
    async def fetch_for_selected(
        self,
        notes: Sequence[NoteItem],
        *,
        max_reads: Optional[int] = None,
    ) -> CommentFetchStats:
        """对已入选的笔记补采评论。

        **绝不**因为评论采集失败而把笔记从入选集合中移除——
        本函数只读 ``notes``，不修改列表内容，也返回统计而不修改任何笔记。
        """
        t0 = time.perf_counter()
        stats = self.stats
        stats.candidates = len(notes)

        cap = self.max_reads if max_reads is None else max(0, int(max_reads))
        if not notes or cap <= 0:
            stats.elapsed_sec = time.perf_counter() - t0
            return stats

        targets = list(notes[:cap])
        stats.skipped_budget = max(0, len(notes) - len(targets))

        adapter = None
        try:
            adapter = self._make_adapter()
        except Exception as e:
            # 适配器创建失败 → 全部跳过，入选材料不受影响
            stats.failed = len(targets)
            stats.elapsed_sec = time.perf_counter() - t0
            stats.per_note.append(
                {"stage": "adapter_create", "error": f"{type(e).__name__}: {e}"[:200]}
            )
            return stats

        try:
            for idx, note in enumerate(targets):
                url = (note.url or "").strip()
                if not url:
                    stats.failed += 1
                    stats.per_note.append(
                        {"index": idx, "error": "missing_url", "ok": False}
                    )
                    continue

                stats.attempted += 1
                row: Dict[str, Any] = {"index": idx, "url": url, "ok": False}
                try:
                    # 阶段六 A6-11：优先用**滚动加载**通道。
                    # 一次性 `xiaohongshu comments` 只能拿到首屏约 10~20 条
                    #（实测即使 --limit 50 也只有 10 条）；滚动 `.note-scroller`
                    # 容器可拿到 100+ 条（实测 20 → 222 条，24s）。
                    #
                    # 降级：滚动通道不可用（bridge 未连 / 页面结构变化 / 超时）时，
                    # 回落到一次性调用 —— 宁可少拿，也不能一条都拿不到。
                    cres = None
                    if self.use_scrolled:
                        # 能力检测：适配器可能不支持滚动通道
                        # （旧适配器 / 测试替身 / 其它实现）。
                        # 不支持时直接走一次性调用，不报错。
                        _scrolled = getattr(
                            adapter, "fetch_comments_scrolled", None
                        )
                        if callable(_scrolled):
                            cres = await _scrolled(
                                url,
                                limit=self.limit_per_note,
                                max_scrolls=self.max_scrolls,
                            )
                            row["mode"] = "scrolled"
                            if not cres.success:
                                row["scrolled_error"] = str(cres.error or "")[:160]
                                cres = None
                            elif not any(
                                _comment_text_of(r)
                                for r in (getattr(cres, "comments", None) or [])
                            ):
                                # 页面已打开且调用成功但 0 条：可能是懒加载尚未完成。
                                # 换新临时 session 重开页面，最多再采一次（仅一次）。
                                row["scrolled_empty_retry"] = True
                                cres = await _scrolled(
                                    url,
                                    limit=self.limit_per_note,
                                    max_scrolls=self.max_scrolls,
                                )
                                if not cres.success:
                                    row["scrolled_error"] = str(cres.error or "")[:160]
                                    cres = None
                        else:
                            row["mode"] = "oneshot_no_scrolled_support"
                    if cres is None:
                        # 兼容不支持 with_replies 的适配器（旧实现 / 其它后端）
                        try:
                            cres = await adapter.fetch_comments(
                                url,
                                limit=self.limit_per_note,
                                with_replies=self.with_replies,
                            )
                        except TypeError:
                            cres = await adapter.fetch_comments(
                                url, limit=self.limit_per_note
                            )
                        row["mode"] = "oneshot"
                except Exception as e:
                    stats.failed += 1
                    row["error"] = f"{type(e).__name__}: {e}"[:200]
                    stats.per_note.append(row)
                    if self._is_session_failure(e):
                        stats.session_guard = True
                        row["session_guard"] = True
                        self._mark_remaining_skipped(stats, targets, idx, "session_guard")
                        break
                    continue

                if not getattr(cres, "success", False):
                    stats.failed += 1
                    err = getattr(cres, "error", None)
                    row["error"] = str(err)[:200] if err else "empty_result"
                    stats.per_note.append(row)
                    if self._is_session_failure(err):
                        stats.session_guard = True
                        row["session_guard"] = True
                        self._mark_remaining_skipped(stats, targets, idx, "session_guard")
                        break
                    continue

                raw_rows = [
                    r for r in (getattr(cres, "comments", None) or [])
                    if _comment_text_of(r)
                ]
                if not raw_rows:
                    stats.empty += 1
                    row["ok"] = True
                    row["count"] = 0
                    stats.per_note.append(row)
                    continue

                # ── 合并写入 Bundle（不覆盖、不清空已有评论）─────────
                nid = extract_note_id(url, fallback="") or ""
                merged_count = 0
                if nid:
                    try:
                        bundle = merge_comments(
                            nid, raw_rows, max_comments=self.limit_per_note
                        )
                        if bundle is not None:
                            merged_count = len(bundle.comments_raw or [])
                            stats.merged += 1
                            stats.new_comments += len(raw_rows)
                    except Exception as e:
                        row["bundle_error"] = f"{type(e).__name__}: {e}"[:200]

                # ── 更新本次返回的 NoteItem 的评论计数（单调递增）─────
                # 评论原文经 NoteBundle.comments_raw 到达 Writer；
                # 计数必须同步，否则 NoteItem 与 Bundle 不一致。
                try:
                    cur = int(note.comments or 0)
                except (TypeError, ValueError):
                    cur = 0
                note.comments = max(cur, len(raw_rows))

                stats.ok += 1
                row["ok"] = True
                row["count"] = len(raw_rows)
                row["merged_total"] = merged_count
                stats.per_note.append(row)

                if self.sleep_sec > 0:
                    await asyncio.sleep(self.sleep_sec)
        finally:
            try:
                await adapter.aclose()
            except Exception:
                pass

        stats.elapsed_sec = time.perf_counter() - t0
        return stats
