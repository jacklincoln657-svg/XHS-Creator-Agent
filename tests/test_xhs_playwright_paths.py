"""测试浏览器目录与日常号隔离（不启动 Playwright）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.xhs_playwright import (
    BROWSER_PROFILE_DIR,
    BROWSER_PROFILE_TEST_DIR,
    COOKIES_FILE,
    COOKIES_FILE_TEST,
    ENV_PROFILE,
    STATE_FILE,
    STATE_FILE_TEST,
    enable_test_profile_from_argv,
    playwright_paths,
    reset_test_profile_dir,
    resolve_playwright_paths,
)


def test_default_paths_unchanged():
    d = resolve_playwright_paths("default")
    assert d.name == "default"
    assert d.profile_dir == BROWSER_PROFILE_DIR
    assert d.profile_dir == Path("data/raw/xhs_browser_profile")
    assert d.state_file == STATE_FILE
    assert d.cookies_file == COOKIES_FILE
    assert d.allow_storage_state_fallback is True


def test_test_paths_are_isolated():
    t = resolve_playwright_paths("test")
    d = resolve_playwright_paths("default")
    assert t.profile_dir == BROWSER_PROFILE_TEST_DIR
    assert t.profile_dir != d.profile_dir
    assert t.state_file == STATE_FILE_TEST
    assert t.cookies_file == COOKIES_FILE_TEST
    assert t.state_file != d.state_file
    assert t.cookies_file != d.cookies_file
    assert t.allow_storage_state_fallback is False
    assert "test" in str(t.profile_dir)
    assert not str(t.profile_dir).endswith("xhs_browser_profile")


def test_unknown_name_rejected():
    with pytest.raises(ValueError):
        resolve_playwright_paths("other-account")


def test_env_default_when_unset(monkeypatch):
    monkeypatch.delenv(ENV_PROFILE, raising=False)
    assert playwright_paths().name == "default"
    assert playwright_paths().profile_dir == BROWSER_PROFILE_DIR


def test_env_test_does_not_alias_default(monkeypatch):
    monkeypatch.setenv(ENV_PROFILE, "test")
    p = playwright_paths()
    assert p.name == "test"
    assert p.profile_dir == BROWSER_PROFILE_TEST_DIR
    assert p.profile_dir != BROWSER_PROFILE_DIR


def test_reset_test_profile_does_not_touch_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    prod = tmp_path / "data" / "raw" / "xhs_browser_profile" / "Default"
    prod.mkdir(parents=True)
    (prod / "marker_prod").write_text("keep", encoding="utf-8")
    test = tmp_path / "data" / "raw" / "xhs_browser_profile_test" / "Default"
    test.mkdir(parents=True)
    (test / "marker_test").write_text("wipe", encoding="utf-8")
    (tmp_path / "data" / "raw" / "xhs_state.json").write_text("{}", encoding="utf-8")
    (tmp_path / "data" / "raw" / "xhs_state_test.json").write_text("{}", encoding="utf-8")
    reset_test_profile_dir()
    assert (prod / "marker_prod").read_text(encoding="utf-8") == "keep"
    assert not (test / "marker_test").exists()
    assert (tmp_path / "data" / "raw" / "xhs_state.json").exists()
    assert not (tmp_path / "data" / "raw" / "xhs_state_test.json").exists()


def test_cli_flag_sets_env_only(monkeypatch):
    monkeypatch.delenv(ENV_PROFILE, raising=False)
    rest = enable_test_profile_from_argv(["save_xhs_login.py", "--test"])
    assert rest == ["save_xhs_login.py"]
    assert playwright_paths().name == "test"
