"""S8 批次 4.5 · `append_message` 短窗口去重。

⚠️ 背景（S8 批次 4.5 · 2026-12-01 真人走查发现）：
    任何重复触发（双击、网络重试、页面自动恢复）都会让同一条消息写多遍。
    ⇒ 后端这层做**窄口径**兜底。

⚠️ **口径必须窄**（防误伤）：

| 条件 | 取值 |
|---|---|
| 时间窗口 | 60 秒内 |
| 内容 | 逐字相同 |
| action | 相同 |
| role | **非 user**（用户重发同一句是合法的） |
| 范围 | 只看**最后一条** |
"""

import pathlib
import sys
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.session_store import (  # noqa: E402
    _is_duplicate_message,
)


def _m(content, action=None, role="assistant", at=None):
    return {
        "role": role,
        "content": content,
        "action": action,
        "kind": "chat",
        "run_id": None,
        "ref_id": None,
        "at": at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# ── ① 应该去重 ────────────────────────────────────────────────────────

def test_same_content_same_action_within_window_is_duplicate():
    now = datetime.now(timezone.utc)
    last = _m("说明", action="x", at=(now - timedelta(seconds=5)).isoformat())
    new = _m("说明", action="x", at=now.isoformat())
    assert _is_duplicate_message([last], new) is True


def test_duplicate_at_window_boundary_is_duplicate():
    """恰好 60 秒 ⇒ 仍算重复（<= 窗口）。"""
    now = datetime.now(timezone.utc)
    last = _m("说明", action="x", at=(now - timedelta(seconds=60)).isoformat())
    new = _m("说明", action="x", at=now.isoformat())
    assert _is_duplicate_message([last], new) is True


# ── ② 不应该去重（防误伤）──────────────────────────────────────────────

def test_outside_window_is_not_duplicate():
    """超过窗口 ⇒ 保留（真实数据里 3 小时后的重复是**合法**的）。"""
    now = datetime.now(timezone.utc)
    last = _m("说明", action="x", at=(now - timedelta(hours=3)).isoformat())
    new = _m("说明", action="x", at=now.isoformat())
    assert _is_duplicate_message([last], new) is False


def test_different_content_is_not_duplicate():
    last = _m("说明 A", action="x")
    new = _m("说明 B", action="x")
    assert _is_duplicate_message([last], new) is False


def test_different_action_is_not_duplicate():
    """同内容不同 action ⇒ 不同语义 ⇒ 保留。"""
    last = _m("同一段", action="a")
    new = _m("同一段", action="b")
    assert _is_duplicate_message([last], new) is False


def test_user_message_is_never_deduped():
    """⚠️ 用户**发两遍同一句话**是合法的（误触/重试）⇒ 绝不去重。"""
    now = datetime.now(timezone.utc)
    last = _m(
        "我想写《小小梦魇2》",
        role="user",
        at=(now - timedelta(seconds=2)).isoformat(),
    )
    new = _m("我想写《小小梦魇2》", role="user", at=now.isoformat())
    assert _is_duplicate_message([last], new) is False


def test_not_adjacent_is_not_duplicate():
    """⚠️ 中间隔了别的消息 ⇒ 不是「紧邻重复」⇒ 保留。"""
    now = datetime.now(timezone.utc)
    msgs = [
        _m("说明", action="x", at=(now - timedelta(seconds=5)).isoformat()),
        _m("别的消息", action="y", at=(now - timedelta(seconds=3)).isoformat()),
    ]
    new = _m("说明", action="x", at=now.isoformat())
    assert _is_duplicate_message(msgs, new) is False


def test_empty_history_is_not_duplicate():
    assert _is_duplicate_message([], _m("说明", action="x")) is False


def test_broken_timestamp_is_not_duplicate():
    """时间戳坏了 ⇒ 保守（不去重）。"""
    last = _m("说明", action="x", at="not-a-timestamp")
    new = _m("说明", action="x")
    assert _is_duplicate_message([last], new) is False


def test_naive_timestamp_treated_as_utc():
    """无时区的时间戳 ⇒ 按 UTC 处理（不报错）。"""
    now = datetime.now(timezone.utc)
    last = _m(
        "说明",
        action="x",
        at=(now - timedelta(seconds=5)).replace(tzinfo=None).isoformat(),
    )
    new = _m("说明", action="x", at=now.isoformat())
    assert _is_duplicate_message([last], new) is True
