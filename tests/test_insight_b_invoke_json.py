"""共享调用工具 `invoke_json` 的完整性检测。

覆盖实测缺陷（A2，2026-12-15）：服务端截断时仍返回 `finish_reason='stop'`，
因此必须同时检查结束原因**和** JSON 结构是否闭合。
"""

from __future__ import annotations

from typing import Any, List

import pytest

from app.services.research.insight_b_stages import (
    JsonParseError,
    invoke_json,
    json_complete,
)


class _Resp:
    def __init__(self, content: str, finish_reason: str = "stop"):
        self.content = content
        self.response_metadata = {"finish_reason": finish_reason}


class _FakeLLM:
    def __init__(self, resp: _Resp):
        self.resp = resp
        self.calls: List[dict] = []

    def invoke(self, prompt: str, **kwargs: Any) -> _Resp:
        self.calls.append({"prompt": prompt, **kwargs})
        return self.resp


def _factory(llm: _FakeLLM):
    return lambda _t: llm


class TestInvokeJson:
    def test_valid_output_parsed(self):
        llm = _FakeLLM(_Resp('{"a": 1}'))
        assert invoke_json(_factory(llm), 0.2, "p") == {"a": 1}

    def test_length_finish_reason_raises_with_raw(self):
        llm = _FakeLLM(_Resp('{"a": 1}', finish_reason="length"))
        with pytest.raises(JsonParseError) as exc:
            invoke_json(_factory(llm), 0.2, "p")
        assert exc.value.raw == '{"a": 1}'
        assert "finish_reason" in str(exc.value)

    def test_truncated_but_finish_stop_raises(self):
        """⭐ 实测缺陷回归：结束原因正常，但内容是半截 JSON。"""
        llm = _FakeLLM(_Resp('{"a": 1, "b": [1, 2'))
        with pytest.raises(JsonParseError) as exc:
            invoke_json(_factory(llm), 0.2, "p")
        assert "截断" in str(exc.value)
        assert exc.value.raw

    def test_unterminated_string_raises(self):
        llm = _FakeLLM(_Resp('{"a": "没说完'))
        with pytest.raises(JsonParseError):
            invoke_json(_factory(llm), 0.2, "p")

    def test_max_tokens_defaults_to_setting(self):
        """不传 ⇒ 用 `insight_b_max_output_tokens`（真实故障驱动：截断导致 B 层失败）。"""
        from app.core.config import settings

        llm = _FakeLLM(_Resp('{"a": 1}'))
        invoke_json(_factory(llm), 0.2, "p")
        assert llm.calls[0]["max_tokens"] == settings.insight_b_max_output_tokens

        llm2 = _FakeLLM(_Resp('{"a": 1}'))
        invoke_json(_factory(llm2), 0.2, "p", max_tokens=4321)
        assert llm2.calls[0]["max_tokens"] == 4321


class TestJsonComplete:
    def test_valid(self):
        assert json_complete('{"a": [1, 2], "b": "含 } 的文本"}')

    def test_incomplete(self):
        assert not json_complete('{"a": [1, 2')
        assert not json_complete('{"a": "x')
        assert not json_complete('{"a": 1}}')
        assert not json_complete('{"a": "x\\"}')
