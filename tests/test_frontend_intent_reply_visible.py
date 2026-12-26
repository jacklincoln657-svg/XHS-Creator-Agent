# -*- coding: utf-8 -*-
"""前端静态回归：Agent 的意图回复必须可见（2026-12-01 修正）。

事故：`topic_research.html` 把 Agent 对用户意图的正式回复（Brief 的
`assistant_reply`）以 `kind:'status'` + `action:'preview'` 落进会话。
而 `shouldHideMachineStatus` 的隐藏表含 `preview: true`，且只对
`kind==='chat'` 放行 ⇒ **该回复整段被吞**，用户只看到按钮，
看不到 Agent 说了什么。

历史证据：2026-10-26 起共 24 条 `status`+`preview` 消息，
content 全部 >30 字，**全部被隐藏**。

本测试只做静态断言（不联网、不跑前端）。
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "static" / "topic_research.html"


def _read() -> str:
    return HTML.read_text(encoding="utf-8")


def test_intent_reply_message_is_chat_kind():
    """preview 阶段落库的意图回复必须是 kind='chat'（否则被隐藏）。"""
    html = _read()
    # 定位 append_message 里带 action:'preview' 的那一处
    m = re.search(
        r"append_message:\s*\{[^}]*?content:\s*say[^}]*?action:\s*'preview'",
        html,
        re.S,
    )
    assert m, "未找到 preview 阶段的 append_message"
    block = m.group(0)
    assert "kind: 'chat'" in block, (
        "preview 阶段的意图回复 kind 必须是 'chat' —— "
        "否则 shouldHideMachineStatus 会把它整段隐藏（2026-12-01 事故）"
    )
    assert "kind: 'status'" not in block, (
        "preview 阶段的意图回复不得使用 kind:'status'（会被隐藏）"
    )


def test_should_hide_machine_status_allows_chat():
    """隐藏规则必须保留 chat 放行口 —— 否则改 chat 也显示不出来。"""
    html = _read()
    assert "if (m.kind === 'chat') return false;" in html, (
        "shouldHideMachineStatus 必须保留 kind==='chat' 的放行分支"
    )
    # 真正的机器状态仍要隐藏
    for act in ("start_run", "run_done", "targeted_preview"):
        assert f"{act}: true" in html, f"{act} 必须仍在隐藏表中"
    assert "preview: true" in html, "preview 必须仍在隐藏表中（只对非 chat 生效）"


def test_hidden_status_still_hidden_for_machine_actions():
    """机器状态消息（kind='status'）仍必须被隐藏 —— 不得因本次修正而泄露。"""
    html = _read()
    m = re.search(r"function shouldHideMachineStatus\(m\)\s*\{(.*?)\n  \}", html, re.S)
    assert m, "未找到 shouldHideMachineStatus"
    body = m.group(1)
    assert "m.kind === 'error'" in body
    assert "return true" in body
