# -*- coding: utf-8 -*-
from app.services.creator_experience_utils import (
    coerce_allow_fictional_experience,
    is_provided_creator_experience,
)


def test_is_provided_creator_experience_rejects_placeholders():
    assert is_provided_creator_experience(None) is False
    assert is_provided_creator_experience("") is False
    assert is_provided_creator_experience("   ") is False
    assert is_provided_creator_experience("（无）") is False
    assert is_provided_creator_experience("(无)") is False
    assert is_provided_creator_experience("无") is False
    assert is_provided_creator_experience("没有") is False


def test_is_provided_creator_experience_accepts_real_text():
    assert is_provided_creator_experience("去年我关掉工作室后去朋友店里帮忙") is True
    # 含「无」子串但不能整串相等 —— 不应误杀
    assert is_provided_creator_experience("无奈之下我换了思路") is True


def test_coerce_allow_fictional_defaults_true():
    assert coerce_allow_fictional_experience(None) is True
    assert coerce_allow_fictional_experience(True) is True
    assert coerce_allow_fictional_experience(False) is False
    assert coerce_allow_fictional_experience("false") is False
    assert coerce_allow_fictional_experience("1") is True
