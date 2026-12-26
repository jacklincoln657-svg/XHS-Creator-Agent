# -*- coding: utf-8 -*-
"""采集前置检查的单元测试（不启动真实浏览器）。"""
from __future__ import annotations

from app.services.research import crawl_preflight as pf


def test_run_preflight_all_ok(monkeypatch):
    monkeypatch.setattr(pf, "bridge_connected", lambda: (True, "浏览器桥已连接"))
    monkeypatch.setattr(pf, "port_open", lambda port: True)
    monkeypatch.setattr(pf, "opencli_main_js", lambda: __file__)
    monkeypatch.setattr(pf, "start_chrome", lambda: (_ for _ in ()).throw(AssertionError))

    res = pf.run_preflight(fix=True)
    assert res.ok is True
    assert res.fixed is False


def test_run_preflight_reports_problems_without_raising(monkeypatch):
    monkeypatch.setattr(pf, "bridge_connected", lambda: (False, "未连接"))
    monkeypatch.setattr(pf, "port_open", lambda port: False)
    monkeypatch.setattr(pf, "opencli_main_js", lambda: None)
    monkeypatch.setattr(pf, "chrome_running", lambda: True)

    res = pf.run_preflight(fix=False)
    assert res.ok is False
    assert any("[失败] 浏览器桥" in line for line in res.lines)
    assert any("MCP 端口" in line for line in res.lines)


def test_run_preflight_fix_starts_chrome_and_recovers(monkeypatch):
    state = {"connected": False}
    calls = []

    def fake_bridge():
        return state["connected"], "已连接" if state["connected"] else "未连接"

    def fake_start():
        calls.append("start")
        state["connected"] = True
        return True

    monkeypatch.setattr(pf, "bridge_connected", fake_bridge)
    monkeypatch.setattr(pf, "chrome_running", lambda: False)
    monkeypatch.setattr(pf, "start_chrome", fake_start)
    monkeypatch.setattr(pf, "port_open", lambda port: True)
    monkeypatch.setattr(pf, "opencli_main_js", lambda: __file__)
    monkeypatch.setattr(pf.time, "sleep", lambda s: None)

    res = pf.run_preflight(fix=True, wait_sec=10)
    assert calls == ["start"]
    assert res.bridge_ok is True
    assert res.fixed is True


def test_run_preflight_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bridge exploded")

    monkeypatch.setattr(pf, "bridge_connected", boom)
    monkeypatch.setattr(pf, "port_open", lambda port: True)
    monkeypatch.setattr(pf, "opencli_main_js", lambda: __file__)

    res = pf.run_preflight(fix=False)
    assert res.bridge_ok is False
    assert "检查异常" in res.bridge_message
