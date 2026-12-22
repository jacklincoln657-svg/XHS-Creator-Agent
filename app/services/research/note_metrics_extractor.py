"""笔记互动计数提取（点赞 / 收藏 / 评论）—— 三采集入口共享单一真源。

## 背景（阶段五 A4 修复）

`_crawl_playwright` / `_crawl_opencli` 走 `_fetch_note_detail`，该方法用
**Open Graph meta 标签**取互动数：

    meta[name='og:xhs:note_like'] / note_collect / note_comment

实测（2026-11-19 探针 `probe_a3_engagement.py`）：小红书详情页**已不再输出**
这三个 meta 标签（`raw: None`），导致两个入口的 `likes/collects/comments`
**全部为 0**，而 `metrics_known` 停留在 `None`。

后果（均为真实缺陷，非风格问题）：
1. **排序退化**：v7 排序第一键是互动档，全 0 → 全部落 `medium` 档，
   实际只剩 `direction_level` + `stage_a_order` 参与排序。
2. **`min_*` 门槛失效**：显式设 `min_likes=50` 时，0 < 50 → **一篇都选不出来**。
3. **语义谎言**：`metrics_known=None` 按 `metrics_from_bundle` 的历史兼容语义
   会被当作"真实 0"，而非"未知"。

## 修复方式

本模块提供**唯一**的互动计数提取实现，供三条采集路径共用：
- `_crawl_hybrid` → `HybridBodyFetcher`（原本已用 DOM + state 实现）
- `_crawl_playwright` → `_fetch_note_detail`（原本只用失效的 og-meta）
- `_crawl_opencli` → `_deep_fetch_opencli`（同上）

提取逻辑沿用 `hybrid_body_fetcher` 的**生产验证过**实现：
1. **DOM 优先**：`.like-wrapper .count` / `.collect-wrapper .count` /
   `.chat-wrapper .count`（正常渲染时最准确）。
2. **state 兜底**：DOM 不完整时读 `window.__INITIAL_STATE__.feed.undertakeNote`
   的 `interactInfo`（hydration 完成前即可读到，不受「瞬时渲染态」影响）。
3. **身份校验**：state 来源**必须**通过笔记 ID 比对（防跨笔记互动数据错配）；
   ID 不一致则不使用。DOM 已取得的有效数据不受此限制。
4. **完整性语义**：三项**全部**解析成功 → `complete=True`；任一无法识别 →
   `complete=False`，该组**不写入** Bundle（明确未知，绝不冒充真实 0）。

## 解析规则（与阶段三第 4 项锁定口径一致）

- `"9"` / `"25"` / `"0"` → 整数
- `"收藏"` → 0（collects 零值标签）；`"评论"` → 0（comments 零值标签）
- `"1.2万"` → 12000；`"1w"` → 10000；`"1k"` → 1000
- ⚠️ `"赞"` **不是**零值标签 —— 实测它是计数节点的**瞬时渲染态**
  （hydration 完成前显示动词，真实值可能是任意非零数）→ 必须判 unknown
- 空文本 / 其它无法识别的文字 → unknown（`None`），**不得**默认转 0
"""

from __future__ import annotations

from typing import Any, Dict, Optional

__all__ = [
    "LIKE_COUNT_SELECTOR",
    "COLLECT_COUNT_SELECTOR",
    "COMMENT_COUNT_SELECTOR",
    "ZERO_LABELS",
    "AMBIGUOUS_LABELS",
    "parse_count_text",
    "extract_metrics_from_state",
    "extract_metrics",
]


# ── 互动计数选择器 ──────────────────────────────────────────────────────────
# 三个计数器位于同一 .interact-container 内，要么都有要么都没有。
LIKE_COUNT_SELECTOR = ".like-wrapper .count"
COLLECT_COUNT_SELECTOR = ".collect-wrapper .count"
COMMENT_COUNT_SELECTOR = ".chat-wrapper .count"

# 明确的零值标签：PW 在计数为 0 时渲染中文标签而不是 "0"。
# 只在各自对应选择器中识别；不把任意非数字文字都当成 0。
ZERO_LABELS = {
    "收藏": 0,   # collects 零值标签
    "评论": 0,   # comments 零值标签
}

# ⚠️ 「赞」**不是**零值标签：实测它是计数节点的**瞬时渲染态**
# （hydration 完成前显示动词，真实值可能是 3、2 等任意非零数）。
# 因此「赞」必须判为 unknown，绝不可当作 0。
# 该场景由 window.__INITIAL_STATE__ 的 interactInfo 兜底。
AMBIGUOUS_LABELS = {
    "赞",
}


def parse_count_text(text: Optional[str]) -> Optional[int]:
    """解析单个互动计数文本。

    规则（阶段三第 4 项锁定）：
    - "9" / "25" / "0" → 整数
    - "收藏" → 0（collects 零值标签）；"评论" → 0（comments 零值标签）
    - "1.2万" → 12000；"1w" → 10000；"1k" → 1000
    - 无元素 / 空文本 / 其它无法识别的文字 → None（unknown，**不得**默认转 0）

    返回 None 表示 unknown，调用方据此判定整组三项是否完整。
    """
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    # 明确的零值标签（只认这两个词）
    if s in ZERO_LABELS:
        return ZERO_LABELS[s]
    # 歧义标签（如「赞」= 瞬时渲染态，真实值未知）→ unknown，绝不当 0
    if s in AMBIGUOUS_LABELS:
        return None
    # 数字与缩写（支持 1.2万 / 1w / 1k / 千分位）
    # XHSCrawler._parse_number 是实例方法；用 __new__ 绕过 __init__ 只取纯函数能力。
    try:
        from app.services.local_site_crawler_service import XHSCrawler

        crawler = XHSCrawler.__new__(XHSCrawler)
        parsed = crawler._parse_number(s)
    except Exception:
        parsed = 0
    # _parse_number 对无数字文本返回 0 → 视为无法识别（unknown），不当作真实 0
    if parsed == 0 and not any(ch.isdigit() for ch in s):
        return None
    return int(parsed)


async def _safe_text(element, selector: str) -> Optional[str]:
    """读取单个选择器的文本；失败/空 → None。"""
    try:
        loc = element.locator(selector).first
        if await loc.count() > 0:
            text = await loc.inner_text()
            return text.strip() if text and text.strip() else None
    except Exception:
        pass
    return None


async def extract_metrics_from_state(
    page, *, expected_note_id: str = ""
) -> Dict[str, Any]:
    """从 ``window.__INITIAL_STATE__`` 读取当前笔记的 interactInfo。

    实测（阶段三第 4 项）：该结构化来源在 t=0（hydration 完成前）即可读到，
    且与 OpenCLI 逐字段一致。相比 DOM 文本，它不受「瞬时渲染态」影响。

    **身份校验（防跨笔记错配）**：state 的 ``items[0]`` 可能残留旧笔记、
    列表缓存或其它内容。因此必须比对 ``noteCard.noteId`` 与当前目标
    ``note_id``；不一致或无法确认时返回不完整（unknown），
    绝不使用来路不明的互动计数。DOM 已取得的有效数据不受此限制。

    返回 {"complete": bool, "likes": Optional[int], ..., "id_match": bool}
    """
    raw = await page.evaluate(
        """() => {
            try {
                const st = window.__INITIAL_STATE__;
                if (!st || !st.feed) return null;
                const u = st.feed.undertakeNote;
                const box = u && (u._rawValue || u);
                const items = box && box.items;
                if (!items || !items.length) return null;
                const nc = items[0] && items[0].noteCard;
                if (!nc) return null;
                return {
                    noteId: nc.noteId || nc.id || '',
                    likedCount: nc.interactInfo && nc.interactInfo.likedCount,
                    collectedCount: nc.interactInfo && nc.interactInfo.collectedCount,
                    commentCount: nc.interactInfo && nc.interactInfo.commentCount,
                };
            } catch (e) { return null; }
        }"""
    )
    if not isinstance(raw, dict):
        return {
            "complete": False,
            "likes": None,
            "collects": None,
            "comments": None,
            "raw": {},
            "id_match": False,
        }

    # ── 身份校验：state 的笔记 ID 必须与目标一致 ──
    state_id = str(raw.get("noteId") or "").strip()
    target_id = str(expected_note_id or "").strip()
    id_match = bool(state_id) and bool(target_id) and state_id == target_id
    if not id_match:
        return {
            "complete": False,
            "likes": None,
            "collects": None,
            "comments": None,
            "raw": {
                "likes": raw.get("likedCount"),
                "collects": raw.get("collectedCount"),
                "comments": raw.get("commentCount"),
            },
            "id_match": False,
            "state_note_id": state_id,
            "target_note_id": target_id,
        }

    # 空字符串是「真实 0」的另一种表示（collectedCount:"" → 收藏=0）
    def _num(v: Any) -> Optional[int]:
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return int(v)
        s = str(v).strip()
        if not s:
            return 0          # 空字符串 = 真实 0
        return parse_count_text(s)

    likes = _num(raw.get("likedCount"))
    collects = _num(raw.get("collectedCount"))
    comments = _num(raw.get("commentCount"))
    return {
        "complete": all(v is not None for v in (likes, collects, comments)),
        "likes": likes,
        "collects": collects,
        "comments": comments,
        "raw": {
            "likes": raw.get("likedCount"),
            "collects": raw.get("collectedCount"),
            "comments": raw.get("commentCount"),
        },
        "id_match": True,
        "state_note_id": state_id,
        "target_note_id": target_id,
    }


async def extract_metrics(
    page, *, expected_note_id: str = ""
) -> Dict[str, Any]:
    """从详情页提取三项互动计数。

    两个来源（按优先级）：
    1. **DOM 文本**：``.like-wrapper .count`` / ``.collect-wrapper .count`` /
       ``.chat-wrapper .count``。正常渲染时最准确。
    2. **window.__INITIAL_STATE__ 的 interactInfo**：结构化来源，
       在 hydration 完成前即可读到，用于兜住 DOM 的「瞬时渲染态」
       （实测：计数节点会短暂显示「赞」而不是真实数字）。
       **必须先通过笔记 ID 身份校验**（与 ``expected_note_id`` 一致），
       否则不使用（防跨笔记互动数据错配）。

    返回 {"complete": bool, "likes": Optional[int], "collects": Optional[int],
          "comments": Optional[int], "raw": {...}, "source": str}

    complete=True 仅当三项**全部**成功解析（含真实 0 与中文零值标签）。
    任一项无法识别 → complete=False，且该组不写入 Bundle。
    """
    raw: Dict[str, Optional[str]] = {}
    parsed: Dict[str, Optional[int]] = {}

    for key, selector in (
        ("likes", LIKE_COUNT_SELECTOR),
        ("collects", COLLECT_COUNT_SELECTOR),
        ("comments", COMMENT_COUNT_SELECTOR),
    ):
        text = await _safe_text(page, selector)
        raw[key] = text
        parsed[key] = parse_count_text(text)

    source = "dom"
    if not all(parsed.get(k) is not None for k in ("likes", "collects", "comments")):
        # DOM 不完整 → 用结构化来源补齐（仍只补缺失项，不覆盖已解析值）
        try:
            st = await extract_metrics_from_state(
                page, expected_note_id=expected_note_id
            )
        except Exception:
            st = {"complete": False, "likes": None, "collects": None,
                  "comments": None, "raw": {}, "id_match": False}
        if st.get("complete") and st.get("id_match"):
            for k in ("likes", "collects", "comments"):
                if parsed.get(k) is None and st.get(k) is not None:
                    parsed[k] = st[k]
                    raw[k] = st.get("raw", {}).get(k)
            source = "dom+state"
        elif st.get("id_match") is False:
            # ID 不匹配 → 明确不使用 state（防跨笔记错配）
            source = "dom+state_rejected_id_mismatch"

    complete = all(parsed.get(k) is not None for k in ("likes", "collects", "comments"))
    return {
        "complete": complete,
        "likes": parsed.get("likes"),
        "collects": parsed.get("collects"),
        "comments": parsed.get("comments"),
        "raw": raw,
        "source": source,
    }
