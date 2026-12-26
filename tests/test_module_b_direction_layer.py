"""Module B 阶段 2 切片二增量：方向分层读者需求（UNIT，不调 LLM）。

覆盖：
- 方向归属由**证据的作品归属**程序判定，不采信 LLM 自述
- 同垂直领域多内容方向 → 方向级需求与跨方向共同需求分开保留
- 方向级需求不被排除（保留 + 标注归属方向）
- 跨方向共同需求必须证据跨 ≥2 个方向
- 无方向信息时需求标记 unassigned（不假装有方向归属）
- 不同方向的需求不得被合并成一条笼统结论
- 报告层：方向级与跨方向需求分区展示，垂直领域标 unknown

**产品背景**：我们是垂直账号 Agent。一个账号内部有多个内容方向
（剧情分析 / 战力分析 / 角色解读），这些方向属于同一垂直领域。
不同方向的读者需求不能混为一谈，但也不能互相排除 ——
方向级需求是该方向读者的真实需求，跨方向共同需求才是账号层面共性。
"""

from __future__ import annotations

import pytest

from app.models.module_b_analysis import (
    CommentSignal,
    ContentDirection,
    ReaderNeed,
    SingleNoteCommentAnalysis,
)
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
)
from app.services.module_b_account_synthesis import (
    synthesize_reader_needs,
    synthesize_reader_needs_layered,
)

# ─────────────────────────── fixtures ───────────────────────────


def _work(
    note_id: str,
    body: str,
    comments: list[str] | None = None,
) -> OwnWorkRecord:
    return OwnWorkRecord(
        note_id=note_id,
        title=f"标题{note_id}",
        content=body,
        body_status="success",
        comments_status="success",
        comments=[
            OwnCommentRecord(
                note_id=note_id,
                comment_id=f"{note_id}_c{i}",
                text=t,
                attribution_ok=True,
                likes=1,
            )
            for i, t in enumerate(comments or [])
        ],
    )


def _single(
    note_id: str,
    *,
    signals: list[tuple[str, str]] | None = None,
) -> SingleNoteCommentAnalysis:
    return SingleNoteCommentAnalysis(
        note_id=note_id,
        title=f"标题{note_id}",
        status="success",
        comment_signals=[
            CommentSignal(
                signal_type=t,  # type: ignore[arg-type]
                excerpt=e,
                note_id=note_id,
                verified=True,
            )
            for t, e in (signals or [])
        ],
    )


def _direction(did: str, name: str, note_ids: list[str]) -> ContentDirection:
    return ContentDirection(
        direction_id=did,
        name=name,
        topic=name,
        note_ids=note_ids,
        work_count=len(note_ids),
    )


# ─────────────────── 垂直账号夹具（同垂直，多方向） ───────────────────
# 动漫垂直账号：剧情分析 / 战力分析 / 角色解读
_ANIME_WORKS = [
    _work(
        "a1",
        "这一集剧情的反转处理得比前作更克制，叙事节奏值得细说。",
        ["想看更多剧情伏笔分析", "伏笔到底在哪"],
    ),
    _work(
        "a2",
        "关于女主角这个角色的动机分析，她的行为其实有迹可循。",
        ["想看角色成长线梳理", "求人物性格分析"],
    ),
    _work(
        "a3",
        "战力体系拆解，越级挑战的设定在后续作品里怎么维持平衡。",
        ["想看角色实力对比", "数据不对吧"],
    ),
    _work(
        "a4",
        "推荐几部适合入坑的同类作品，入门顺序也有讲究。",
        ["想看更多入坑推荐", "求书单"],
    ),
]

_ANIME_DIRECTIONS = [
    _direction("dir_plot", "剧情分析", ["a1"]),
    _direction("dir_char", "角色解读", ["a2"]),
    _direction("dir_power", "战力分析", ["a3"]),
    _direction("dir_rec", "作品推荐", ["a4"]),
]


# ─────────────── 1. 方向归属由程序判定 ───────────────


def test_need_level_program_assigned_not_by_llm(monkeypatch):
    """LLM 可以瞎说方向，但 level 必须由证据的作品归属决定。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        needs = [
            {
                "description": "读者想看更多深度分析",
                "signal_ids": ["a1#0", "a3#0"],
                "counter_signal_ids": [],
                # LLM 自述是「方向级」，但证据跨了两个方向
                "level": "direction",
                "direction_ids": ["dir_plot"],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())

    singles = [
        _single("a1", signals=[("question", "想看更多剧情伏笔分析")]),
        _single("a3", signals=[("question", "想看角色实力对比")]),
    ]
    needs, _diag = synthesize_reader_needs(
        singles,
        _ANIME_WORKS,
        directions=[_direction("dir_plot", "剧情分析", ["a1"]),
                    _direction("dir_power", "战力分析", ["a3"])],
    )
    assert len(needs) == 1
    n = needs[0]
    # 程序判定：证据跨 2 个方向 → cross_direction（无视 LLM 自述）
    assert n.level == "cross_direction"
    assert set(n.direction_ids) == {"dir_plot", "dir_power"}
    assert set(n.direction_names) == {"剧情分析", "战力分析"}


def test_single_direction_need_marked_direction_level(monkeypatch):
    """证据全在一个方向 → direction 级。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        needs = [
            {
                "description": "战力对比想要更细的维度",
                "signal_ids": ["a3#0", "a3#1"],
                "counter_signal_ids": [],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())

    singles = [
        _single("a3", signals=[("question", "想看角色实力对比"), ("objection", "数据不对吧")]),
    ]
    needs, _diag = synthesize_reader_needs(
        singles,
        _ANIME_WORKS,
        directions=[_direction("dir_power", "战力分析", ["a3"])],
    )
    assert len(needs) == 1
    assert needs[0].level == "direction"
    assert needs[0].direction_ids == ["dir_power"]
    assert needs[0].direction_names == ["战力分析"]


def test_need_without_direction_info_is_unassigned(monkeypatch):
    """没有方向信息 → unassigned，不假装有方向归属。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        needs = [
            {
                "description": "想知道更多细节",
                "signal_ids": ["a1#0"],
                "counter_signal_ids": [],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())

    singles = [_single("a1", signals=[("question", "想看更多剧情伏笔分析")])]
    needs, _diag = synthesize_reader_needs(singles, _ANIME_WORKS, directions=[])
    assert len(needs) == 1
    assert needs[0].level == "unassigned"
    assert needs[0].direction_ids == []


# ─────────────── 2. 分层综合：方向级 + 跨方向 ───────────────


def test_layered_synthesis_keeps_direction_needs(monkeypatch):
    """方向级需求必须保留（不能因为不是跨方向就被排除）。"""
    import app.services.module_b_account_synthesis as syn

    def _fake_chain(_path, _schema, payload):
        block = payload["signals_block"]
        # 跨方向分组：包含全部方向的作品
        if "a1" in block and "a3" in block:
            return type(
                "_Out",
                (),
                {
                    "needs": [
                        {
                            "description": "各方向读者都希望论据更充分",
                            "signal_ids": ["a1#0", "a3#0"],
                            "counter_signal_ids": [],
                            "signal_type": "question",
                        }
                    ],
                    "insufficient_reason": "",
                },
            )()
        # 单方向分组：按该方向的作品输出对应的需求
        label = {
            "a1": ("剧情分析方向的读者想看伏笔", "a1#0"),
            "a2": ("角色解读方向的读者想看成长线", "a2#0"),
            "a3": ("战力分析方向的读者想看角色实力对比", "a3#0"),
            "a4": ("作品推荐方向的读者想看入坑推荐", "a4#0"),
        }
        desc = None
        sig = None
        for nid, (d, s) in label.items():
            if f"note_id={nid}" in block:
                desc, sig = d, s
                break
        if desc is None:
            return type(
                "_Out",
                (),
                {"needs": [], "insufficient_reason": "无匹配分组"},
            )()
        return type(
            "_Out",
            (),
            {
                "needs": [
                    {
                        "description": desc,
                        "signal_ids": [sig],
                        "counter_signal_ids": [],
                        "signal_type": "question",
                    }
                ],
                "insufficient_reason": "",
            },
        )()

    monkeypatch.setattr(syn, "_invoke_chain", _fake_chain)

    singles = [
        _single("a1", signals=[("question", "想看更多剧情伏笔分析")]),
        _single("a2", signals=[("question", "想看角色成长线梳理")]),
        _single("a3", signals=[("question", "想看角色实力对比")]),
        _single("a4", signals=[("question", "想看更多入坑推荐")]),
    ]
    dir_needs, cross_needs, diag = synthesize_reader_needs_layered(
        singles, _ANIME_WORKS, _ANIME_DIRECTIONS
    )

    # 方向级需求保留（各方向各自的需求都在）
    assert len(dir_needs) == 4
    assert all(n.level == "direction" for n in dir_needs)
    assert {n.direction_names[0] for n in dir_needs} == {
        "剧情分析",
        "角色解读",
        "战力分析",
        "作品推荐",
    }

    # 跨方向共同需求保留
    assert len(cross_needs) == 1
    assert cross_needs[0].level == "cross_direction"
    assert len(cross_needs[0].direction_ids) >= 2


def test_layered_synthesis_without_directions_falls_back(monkeypatch):
    """没有方向 → 退回全局归纳，需求标 unassigned。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        needs = [
            {
                "description": "想知道更多细节",
                "signal_ids": ["a1#0", "a2#0"],
                "counter_signal_ids": [],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())

    singles = [
        _single("a1", signals=[("question", "想看更多剧情伏笔分析")]),
        _single("a2", signals=[("question", "想看角色成长线梳理")]),
    ]
    dir_needs, cross_needs, diag = synthesize_reader_needs_layered(
        singles, _ANIME_WORKS, []
    )
    assert dir_needs == []
    assert len(cross_needs) == 1
    assert cross_needs[0].level == "unassigned"
    assert any("no_directions" in d for d in diag)


def test_layered_synthesis_skips_cross_when_only_one_direction_has_signals(
    monkeypatch,
):
    """只有一个方向有评论信号 → 不产出跨方向共同需求（避免单方向样本误导）。"""
    import app.services.module_b_account_synthesis as syn

    monkeypatch.setattr(
        syn,
        "_invoke_chain",
        lambda *a, **k: type(
            "_Out",
            (),
            {
                "needs": [
                    {
                        "description": "战力对比想更细",
                        "signal_ids": ["a3#0"],
                        "counter_signal_ids": [],
                    }
                ],
                "insufficient_reason": "",
            },
        )(),
    )

    singles = [_single("a3", signals=[("question", "想看角色实力对比")])]
    dir_needs, cross_needs, diag = synthesize_reader_needs_layered(
        singles, _ANIME_WORKS, _ANIME_DIRECTIONS
    )
    assert cross_needs == []
    assert any("cross_direction_skipped" in d for d in diag)


def test_layered_dedup_prefers_cross_direction(monkeypatch):
    """同描述需求同时出现在方向级与跨方向 → 保留跨方向那条。"""
    import app.services.module_b_account_synthesis as syn

    calls = {"n": 0}

    def _fake_chain(_path, _schema, payload):
        calls["n"] += 1
        return type(
            "_Out",
            (),
            {
                "needs": [
                    {
                        "description": "读者想要更多论据支撑",
                        "signal_ids": ["a1#0", "a3#0"],
                        "counter_signal_ids": [],
                    }
                ],
                "insufficient_reason": "",
            },
        )()

    monkeypatch.setattr(syn, "_invoke_chain", _fake_chain)

    singles = [
        _single("a1", signals=[("question", "想看更多剧情伏笔分析")]),
        _single("a3", signals=[("question", "想看角色实力对比")]),
    ]
    dir_needs, cross_needs, _diag = synthesize_reader_needs_layered(
        singles,
        _ANIME_WORKS,
        [_direction("dir_plot", "剧情分析", ["a1"]),
         _direction("dir_power", "战力分析", ["a3"])],
    )
    # 跨方向那条存在；方向级那条若同描述则被去重
    assert len(cross_needs) == 1
    descs = [n.description for n in dir_needs]
    assert "读者想要更多论据支撑" not in descs


# ─────────────── 3. 不同方向的需求不得被合并 ───────────────


def test_different_direction_needs_not_merged(monkeypatch):
    """战力需求与剧情需求不得合并成一条笼统结论。"""
    import app.services.module_b_account_synthesis as syn

    def _fake_chain(_path, _schema, payload):
        block = payload["signals_block"]
        if "战力分析" in block and "剧情分析" not in block:
            return type(
                "_Out",
                (),
                {
                    "needs": [
                        {
                            "description": "想看角色实力对比",
                            "signal_ids": ["a3#0"],
                            "counter_signal_ids": [],
                        }
                    ],
                    "insufficient_reason": "",
                },
            )()
        if "剧情分析" in block and "战力分析" not in block:
            return type(
                "_Out",
                (),
                {
                    "needs": [
                        {
                            "description": "想了解剧情伏笔",
                            "signal_ids": ["a1#0"],
                            "counter_signal_ids": [],
                        }
                    ],
                    "insufficient_reason": "",
                },
            )()
        return type(
            "_Out",
            (),
            {"needs": [], "insufficient_reason": "样本不足以形成跨方向结论"},
        )()

    monkeypatch.setattr(syn, "_invoke_chain", _fake_chain)

    singles = [
        _single("a1", signals=[("question", "想看更多剧情伏笔分析")]),
        _single("a3", signals=[("question", "想看角色实力对比")]),
    ]
    dir_needs, _cross, _diag = synthesize_reader_needs_layered(
        singles,
        _ANIME_WORKS,
        [_direction("dir_plot", "剧情分析", ["a1"]),
         _direction("dir_power", "战力分析", ["a3"])],
    )
    descs = {n.description for n in dir_needs}
    # 两个方向的需求各自保留，没有被合并
    assert "想看角色实力对比" in descs
    assert "想了解剧情伏笔" in descs
    assert "读者希望看到更多有深度的动漫分析" not in descs


# ─────────────── 4. 报告层：分区展示 ───────────────


def test_account_synthesis_splits_direction_and_cross_needs():
    """报告层：方向级与跨方向需求分区，且方向归属可见。"""
    from app.services.module_b_analysis_service import _build_account_synthesis
    from app.services.module_b_corpus_gate import evaluate_corpus_gate

    works = [
        _work("a1", "剧情分析正文内容足够长用于测试。", ["想看更多剧情伏笔分析"]),
        _work("a3", "战力分析正文内容足够长用于测试。", ["想看角色实力对比"]),
    ]
    ds = AccountPerformanceDataset(
        dataset_id="ds_t",
        run_id="r",
        account_user_id="u",
        account_role="own",  # type: ignore[arg-type]
        display_label="测试",
        homepage_url="https://www.xiaohongshu.com/user/profile/x",
        works=works,
    )
    gate = evaluate_corpus_gate(ds)
    dir_needs = [
        ReaderNeed(
            need_id="nd1",
            description="想看角色实力对比",
            level="direction",
            direction_ids=["dir_power"],
            direction_names=["战力分析"],
            work_coverage=1,
            support_count=1,
        )
    ]
    cross_needs = [
        ReaderNeed(
            need_id="nd2",
            description="各方向读者都希望论据更充分",
            level="cross_direction",
            direction_ids=["dir_plot", "dir_power"],
            direction_names=["剧情分析", "战力分析"],
            work_coverage=2,
            repeated_across_works=True,
            support_count=2,
        )
    ]
    syn = _build_account_synthesis(
        ds=ds,
        works=works,
        singles=[],
        directions=[
            _direction("dir_plot", "剧情分析", ["a1"]),
            _direction("dir_power", "战力分析", ["a3"]),
        ],
        needs=dir_needs + cross_needs,
        gate=gate,
        account_role="own",
        direction_needs=dir_needs,
        cross_direction_needs=cross_needs,
    )
    assert len(syn.direction_needs) == 1
    assert len(syn.cross_direction_needs) == 1
    assert syn.coverage["direction_needs"] == 1
    assert syn.coverage["cross_direction_needs"] == 1
    # 方向分层说明
    assert "方向级需求 1 条" in syn.direction_layer_note
    assert "跨方向共同需求 1 条" in syn.direction_layer_note
    # 垂直领域未声明 → unknown，不假装识别了
    assert syn.vertical_domain == "unknown"
    assert syn.vertical_domain_state == "unknown"
    assert any("垂直领域" in x for x in syn.limitations)


def test_account_synthesis_no_cross_direction_states_it():
    """没有跨方向需求时必须如实说明，不得暗示账号层面共性。"""
    from app.services.module_b_analysis_service import _build_account_synthesis
    from app.services.module_b_corpus_gate import evaluate_corpus_gate

    works = [_work("a1", "剧情分析正文内容足够长用于测试。", ["想看更多剧情伏笔分析"])]
    ds = AccountPerformanceDataset(
        dataset_id="ds_t",
        run_id="r",
        account_user_id="u",
        account_role="own",  # type: ignore[arg-type]
        display_label="测试",
        homepage_url="https://www.xiaohongshu.com/user/profile/x",
        works=works,
    )
    gate = evaluate_corpus_gate(ds)
    syn = _build_account_synthesis(
        ds=ds,
        works=works,
        singles=[],
        directions=[_direction("dir_plot", "剧情分析", ["a1"])],
        needs=[],
        gate=gate,
        account_role="own",
    )
    assert any("跨方向共同需求" in x for x in syn.limitations)


# ─────────────── 5. 跨垂直夹具（不得声称已识别垂直领域） ───────────────


def test_cross_vertical_fixture_makes_no_vertical_claim():
    """跨垂直混合语料：可以分析，但不得断言账号属于同一垂直领域。"""
    from app.services.module_b_analysis_service import _build_account_synthesis
    from app.services.module_b_corpus_gate import evaluate_corpus_gate

    mixed = [
        _work("m1", "这一集剧情的反转处理得比前作更克制，叙事节奏值得细说。", ["想看更多分析"]),
        _work("m2", "坚持三个月力量训练后深蹲重量提升，附上训练计划表。", ["求训练计划"]),
        _work("m3", "今天带猫咪去做了绝育，术后需要注意保暖和饮食管理。", ["心疼猫猫"]),
    ]
    ds = AccountPerformanceDataset(
        dataset_id="ds_t",
        run_id="r",
        account_user_id="u",
        account_role="own",  # type: ignore[arg-type]
        display_label="测试",
        homepage_url="https://www.xiaohongshu.com/user/profile/x",
        works=mixed,
    )
    gate = evaluate_corpus_gate(ds)
    syn = _build_account_synthesis(
        ds=ds,
        works=mixed,
        singles=[],
        directions=[],
        needs=[],
        gate=gate,
        account_role="own",
    )
    # 门禁不因跨垂直而阻断（那是垂直领域分类器的事，本切片不做）
    assert syn.vertical_domain_state == "unknown"
    assert any("垂直领域" in x for x in syn.limitations)
    # 无方向 → 需求无方向归属
    assert "未能划分内容方向" in "".join(syn.limitations)


# ─────────────── 6. prompt 约束 ───────────────


def test_reader_need_prompt_has_direction_guidance():
    """prompt 必须包含方向分层指令，否则模型会继续混算。"""
    from pathlib import Path

    text = Path("app/prompts/module_b_reader_need_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "内容方向" in text
    assert "跨方向" in text
    # 必须明确禁止合并不同方向的需求
    assert "不要把不同方向的需求合并" in text


def test_reader_need_prompt_has_no_unescaped_braces():
    """新增方向说明后，prompt 仍不得有裸花括号。"""
    from pathlib import Path
    import re

    text = Path("app/prompts/module_b_reader_need_prompt.txt").read_text(
        encoding="utf-8"
    )
    stripped = text.replace("{{", "").replace("}}", "")
    for m in re.finditer(r"\{([^{}]*)\}", stripped):
        var = m.group(1).strip()
        assert var.isidentifier(), f"未转义花括号：{{{m.group(1)}}}"


def test_signals_block_labels_direction():
    """传给模型的信号必须带方向标注，模型才能区分方向。"""
    from app.services.module_b_account_synthesis import _signals_block

    singles = [_single("a1", signals=[("question", "想看更多剧情伏笔分析")])]
    block = _signals_block(singles, direction_labels={"a1": "剧情分析"})
    assert "剧情分析" in block
    assert "a1#0" in block
