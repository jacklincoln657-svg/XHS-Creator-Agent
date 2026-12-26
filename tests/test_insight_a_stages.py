"""A 层两阶段（A1 按篇画像 → A2 跨篇综合）的结构与证据校验测试。

全部用 Fake LLM，**不调用真实模型**。覆盖：

- A1：非法 `comment_indices` / `evidence_refs` 被剔除并记录；无有效下标的议题被丢弃；
  `local_topic_id` 由程序按过滤后顺序生成；单篇失败被隔离。
- A2：`finish_reason` 截断不得当成功；证据坐标严格限制在 A1 并集内；
  `merged_from` 不存在 / 重复合并 / `by_source` 遗漏；异常证据绑定；程序计数。
- 组合：A2 失败不丢 A1。
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any, Dict, List, Optional

import pytest

from app.services.research.insight_a_stages import (
    A2ValidationError,
    A2_PART_FIELDS,
    A2_PARTS,
    allowed_evidence,
    json_complete,
    note_prompt,
    parse_coord,
    profiles_block,
    run_a1,
    run_a2,
    run_a_stages,
    synthesis_prompt,
    topic_counts,
    validate_profile,
    validate_synthesis,
)
from app.services.research.insight_corpus import CorpusNote, InsightCorpus


# ── 测试替身 ────────────────────────────────────────────────────────────


class _Resp:
    def __init__(self, content: str, finish_reason: str = "stop"):
        self.content = content
        self.response_metadata = {"finish_reason": finish_reason}


class _FakeLLM:
    """按顺序返回预设响应；记录收到的 prompt 与 max_tokens。

    ⚠️ A2 现在是**两路并行**：同一个实例会被两个线程同时调用，
    因此取响应必须加锁，且测试要给足两路 × 尝试次数的响应数。
    """

    def __init__(self, replies: List[Any]):
        self.replies = list(replies)
        self.calls: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def invoke(self, prompt: str, **kwargs: Any) -> _Resp:
        with self._lock:
            self.calls.append({"prompt": prompt, **kwargs})
            if not self.replies:
                raise AssertionError("_FakeLLM 预设响应已用尽（A2 两路需要更多响应）")
            reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, _Resp):
            return reply
        return _Resp(str(reply))


def _factory(llm: _FakeLLM):
    def factory(_temperature: float) -> _FakeLLM:
        return llm

    return factory


class _PartLLM:
    """A2 分路的测试替身：按 Prompt 里的「本轮输出范围」分派响应。

    各次调用是并发执行的，`_FakeLLM` 的「按顺序取」无法确定谁拿到什么，
    所以这里按**这一段 Prompt 要什么**来识别，测试因此与执行顺序无关。
    """

    def __init__(
        self,
        plan: Optional[List[Any]] = None,
        patterns: Optional[List[Any]] = None,
        batch: Optional[List[Any]] = None,
    ):
        self.queues = {
            "plan": list(plan or []),
            "patterns": list(patterns or []),
            "batch": list(batch or []),
        }
        self.calls: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def _kind_of(self, prompt: str) -> str:
        if "全局议题规划" in prompt:
            return "plan"
        if "全局议题已经确定" in prompt:
            return "batch"
        for part, fields in A2_PART_FIELDS.items():
            if part != "topics" and f"只输出这些字段**：`{fields[0]}`" in prompt:
                return part
        raise AssertionError("无法识别这段 Prompt 属于哪一路")

    def invoke(self, prompt: str, **kwargs: Any) -> _Resp:
        kind = self._kind_of(prompt)
        with self._lock:
            self.calls.append({"kind": kind, "prompt": prompt, **kwargs})
            queue = self.queues[kind]
            if queue:
                reply = queue.pop(0)
            elif kind == "batch":
                # 默认：按 Prompt 里分配的 index 生成合法详情。
                reply = _batch_reply(prompt)
            else:
                raise AssertionError(f"{kind} 的预设响应已用尽")
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, _Resp):
            return reply
        return _Resp(str(reply))


_INDEX_LINE = re.compile(r"^- index=(\d+) \| name=(.*?) \| merged_from=(.*)$")


def _batch_indices(prompt: str) -> List[Dict[str, Any]]:
    """从详情阶段的 Prompt 里解析出本批分配的议题。"""
    out: List[Dict[str, Any]] = []
    for line in prompt.splitlines():
        m = _INDEX_LINE.match(line.strip())
        if m:
            out.append(
                {
                    "index": int(m.group(1)),
                    "name": m.group(2),
                    "merged_from": json.loads(m.group(3)),
                }
            )
    return out


def _batch_reply(prompt: str) -> str:
    items = []
    for entry in _batch_indices(prompt):
        sources = sorted({lid.rsplit("-t", 1)[0] for lid in entry["merged_from"]})
        items.append(
            {
                "index": entry["index"],
                "description": "描述",
                "relevance": "direct",
                "by_source": [{"note_id": s, "contribution": "贡献"} for s in sources],
                "interpretation": "解释",
                "evidence_refs": [f"{sources[0]}#0"] if sources else [],
                "counter_evidence_refs": [],
            }
        )
    return json.dumps({"topics": items}, ensure_ascii=False)


def _part_factory(llm: _PartLLM):
    def factory(_temperature: float) -> _PartLLM:
        return llm

    return factory


class _StageLLM(_PartLLM):
    """A1 按顺序取，A2 按段分派（组合测试用）。"""

    def __init__(self, a1: List[Any], plan: List[Any], patterns: List[Any]):
        super().__init__(plan=plan, patterns=patterns)
        self.a1 = list(a1)

    def invoke(self, prompt: str, **kwargs: Any) -> _Resp:
        if "本轮输出范围" not in prompt:
            with self._lock:
                self.calls.append({"kind": "a1", "prompt": prompt, **kwargs})
                if not self.a1:
                    raise AssertionError("A1 预设响应已用尽")
                reply = self.a1.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply if isinstance(reply, _Resp) else _Resp(str(reply))
        return super().invoke(prompt, **kwargs)


def _topics_json(**over: Any) -> str:
    """议题规划阶段的合法输出（只有 name + merged_from）。"""
    base = {
        "summary": "一句话结论",
        "limitations": "只有 A1 画像",
        "overview": "整体情况",
        "topics": [
            {"name": "跨篇议题", "merged_from": ["n1-t1"]},
        ],
    }
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


def _patterns_json(**over: Any) -> str:
    """A2「patterns」那一路的合法输出。"""
    base = {"controversy_axes": [], "discussion_patterns": [], "notable_phenomena": []}
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


def _corpus(*notes: CorpusNote) -> InsightCorpus:
    return InsightCorpus(run_id="r1", notes=list(notes))


def _note(note_id: str = "n1", n: int = 3, body: str = "正文") -> CorpusNote:
    return CorpusNote(
        note_id=note_id,
        url="",
        title=f"标题{note_id}",
        source_keyword="kw",
        comments=[f"评论{i}" for i in range(n)],
        body=body,
    )


BRIEF = {"subject": "主题", "task_goal": "目标", "content_angle": "角度"}
PROMPTS = {
    "insight_corpus_profile_prompt.txt": (
        "A1 {subject} {task_goal} {content_angle} {note_title} {note_body} {count}\n{comments_block}"
    ),
    "insight_corpus_synthesis_prompt.txt": (
        "A2 {subject} {task_goal} {content_angle} {note_count}\n{profiles_block}"
    ),
}


def _a1_json(topics: List[Dict[str, Any]], anomalies: Optional[List[Dict[str, Any]]] = None) -> str:
    return json.dumps(
        {
            "local_topics": topics,
            "atmosphere": "氛围",
            "anomalies": anomalies or [],
        },
        ensure_ascii=False,
    )


def _profile(note_id: str = "n1", topics: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {
        "note_id": note_id,
        "title": "标题",
        "comment_count": 3,
        "atmosphere": "氛围",
        "anomalies": [],
        "local_topics": topics
        or [
            {
                "local_topic_id": f"{note_id}-t1",
                "name": "议题1",
                "description": "描述",
                "discussion_mode": ["分享"],
                "comment_indices": [0, 1],
                "evidence_refs": [0],
            }
        ],
    }


def _a2_json(**over: Any) -> str:
    base: Dict[str, Any] = {
        "summary": "一句话结论",
        "limitations": "只有 A1 画像",
        "overview": "整体情况",
        "topics": [
            {
                "name": "跨篇议题",
                "description": "描述",
                "relevance": "direct",
                "merged_from": ["n1-t1"],
                "by_source": [{"note_id": "n1", "contribution": "贡献"}],
                "interpretation": "解释",
                "evidence_refs": ["n1#0"],
                "counter_evidence_refs": [],
            }
        ],
        "controversy_axes": [],
        "discussion_patterns": [],
        "notable_phenomena": [],
    }
    base.update(over)
    return json.dumps(base, ensure_ascii=False)


# ── A1 ──────────────────────────────────────────────────────────────────


class TestA1:
    def test_local_topic_id_generated_from_filtered_order(self):
        """非法议题被丢弃后，ID 按**保留下来**的顺序连续编号。"""
        note = _note(n=3)
        result = {
            "local_topics": [
                {"name": "坏的", "comment_indices": [99], "evidence_refs": [99]},
                {"name": "好的", "comment_indices": [2], "evidence_refs": [2]},
            ],
            "atmosphere": "",
            "anomalies": [],
        }
        profile, problems = validate_profile(result, note)
        assert [t["name"] for t in profile["local_topics"]] == ["好的"]
        assert profile["local_topics"][0]["local_topic_id"] == "n1-t1"
        assert any("99" in p for p in problems)

    def test_evidence_must_be_subset_of_comment_indices(self):
        note = _note(n=3)
        result = {
            "local_topics": [
                {"name": "t", "comment_indices": [0], "evidence_refs": [0, 2]},
            ],
            "anomalies": [],
        }
        profile, problems = validate_profile(result, note)
        assert profile["local_topics"][0]["evidence_refs"] == [0]
        assert any("evidence_refs" in p for p in problems)

    def test_out_of_range_anomaly_evidence_dropped_not_invented(self):
        note = _note(n=2)
        result = {
            "local_topics": [],
            "anomalies": [
                {"description": "异常", "evidence_refs": [1, 5]},
            ],
        }
        profile, problems = validate_profile(result, note)
        assert profile["anomalies"][0]["evidence_refs"] == [1]
        assert any("5" in p for p in problems)

    def test_anomaly_without_evidence_kept_but_reported(self):
        note = _note(n=2)
        result = {"local_topics": [], "anomalies": [{"description": "异常", "evidence_refs": [9]}]}
        profile, problems = validate_profile(result, note)
        assert profile["anomalies"][0]["evidence_refs"] == []
        assert any("无有效证据坐标" in p for p in problems)

    def test_run_a1_isolates_single_note_failure(self):
        corpus = _corpus(_note("n1"), _note("n2"))
        llm = _FakeLLM([RuntimeError("boom"), RuntimeError("boom"), _a1_json([])])
        out = run_a1(corpus, BRIEF, prompts=PROMPTS, llm_factory=_factory(llm), concurrency=1)
        assert len(out["failed"]) == 1
        assert out["failed"][0]["note_id"] == "n1"
        assert [p["note_id"] for p in out["profiles"]] == ["n2"]

    def test_run_a1_retries_malformed_json(self):
        corpus = _corpus(_note("n1"))
        llm = _FakeLLM(["这不是 JSON", _a1_json([])])
        out = run_a1(corpus, BRIEF, prompts=PROMPTS, llm_factory=_factory(llm), concurrency=1)
        assert len(out["profiles"]) == 1
        assert out["failed"] == []
        # 第二次尝试回灌了上一次的畸形输出
        assert "上一次输出无法解析" in llm.calls[1]["prompt"]

    def test_note_prompt_indexes_comments(self):
        prompt = note_prompt(PROMPTS["insight_corpus_profile_prompt.txt"], _note(n=2), BRIEF)
        assert "[0] 评论0" in prompt and "[1] 评论1" in prompt

    def test_checkpoint_events_carry_progress_index(self):
        """⭐ 长任务要能看出跑到第几篇：A1 事件必须带 `index/total`。"""
        corpus = _corpus(_note("n1"), _note("n2"))
        llm = _FakeLLM([_a1_json([]), _a1_json([])])
        events: List[Dict[str, Any]] = []
        run_a1(
            corpus,
            BRIEF,
            prompts=PROMPTS,
            llm_factory=_factory(llm),
            concurrency=1,
            checkpoint=events.append,
        )
        starts = [e for e in events if e["event"] == "start"]
        assert [(e["index"], e["total"]) for e in starts] == [(1, 2), (2, 2)]
        assert all(e["unit"] for e in starts)

    def test_checkpoint_error_carries_index(self):
        corpus = _corpus(_note("n1"))
        llm = _FakeLLM([RuntimeError("boom"), RuntimeError("boom")])
        events: List[Dict[str, Any]] = []
        run_a1(
            corpus,
            BRIEF,
            prompts=PROMPTS,
            llm_factory=_factory(llm),
            concurrency=1,
            checkpoint=events.append,
        )
        err = [e for e in events if e["event"] == "error"]
        assert err and err[0]["index"] == 1 and err[0]["total"] == 1
        assert "boom" in err[0]["error"]


# ── A2 ──────────────────────────────────────────────────────────────────


class TestA2:
    def test_both_parts_receive_full_profiles(self):
        """⭐ 拆分不得缩小比较范围：每一段都拿到全部画像。"""
        profiles = [_profile("n1"), _profile("n2")]
        llm = _PartLLM(plan=[_topics_json()], patterns=[_patterns_json()])
        run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=1)
        assert {c["kind"] for c in llm.calls} == {"plan", "batch", "patterns"}
        for call in llm.calls:
            assert "n1-t1" in call["prompt"] and "n2-t1" in call["prompt"]

    def test_parts_are_merged_into_one_result(self):
        profiles = [_profile()]
        llm = _PartLLM(
            plan=[_topics_json()],
            patterns=[_patterns_json(controversy_axes=[{"axis": "轴", "description": "d", "sides": [], "relevance": "direct"}])],
        )
        out = run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=1)
        assert out["topics"][0]["name"] == "跨篇议题"
        assert out["controversy_axes"][0]["axis"] == "轴"
        assert {"patterns", "topics:plan", "topics:batch1"} <= set(out["finish_reasons"])
        assert out["topic_stats"]

    def test_patterns_part_failure_fails_whole_a2(self):
        """⭐ 任一路失败 ⇒ 整体失败，且错误能指出是哪一路。"""
        profiles = [_profile()]
        llm = _PartLLM(
            plan=[_topics_json()],
            patterns=[_Resp(_patterns_json(), finish_reason="length")] * 2,
        )
        with pytest.raises(A2ValidationError) as exc:
            run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=2)
        assert any("finish_reason" in v for v in exc.value.violations)

    def test_patterns_evidence_violation_still_caught(self):
        """patterns 路的争议轴引用非法坐标 ⇒ 合并后仍报 violation。"""
        profiles = [_profile()]
        llm = _PartLLM(
            plan=[_topics_json()],
            patterns=[_patterns_json(controversy_axes=[
                {"axis": "轴", "description": "d", "sides": [], "evidence_refs": ["n1#99"], "relevance": "direct"}
            ])],
        )
        with pytest.raises(A2ValidationError) as exc:
            run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=1)
        assert any("不在 A1 已给出的证据坐标内" in v for v in exc.value.violations)

    def test_missing_part_field_is_violation(self):
        """某一路漏掉字段（空数组字段最容易漏）⇒ 必须失败，不能静默当成「没有」。"""
        profiles = [_profile()]
        llm = _PartLLM(
            plan=[_topics_json()],
            patterns=[json.dumps({"controversy_axes": []}, ensure_ascii=False)],
        )
        with pytest.raises(A2ValidationError) as exc:
            run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=1)
        assert any("缺少字段" in v for v in exc.value.violations)

    def test_truncated_output_is_failure_not_success(self):
        """⭐ `finish_reason='length'` ⇒ 失败，绝不把半截 JSON 当成功。"""
        profiles = [_profile()]
        llm = _PartLLM(
            plan=[_Resp(_topics_json(), finish_reason="length")] * 2,
            patterns=[_Resp(_patterns_json(), finish_reason="length")] * 2,
        )
        with pytest.raises(A2ValidationError) as exc:
            run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=2)
        assert any("finish_reason" in v for v in exc.value.violations)

    def test_truncated_but_finish_stop_is_still_failure(self):
        """⭐ 实测缺陷回归：服务端截断时仍返回 `finish_reason='stop'`。

        只看结束原因会把半截 JSON 当成功。必须靠结构完整性判断。
        """
        profiles = [_profile()]
        truncated = _topics_json()[:-40]  # 在字符串中间砍断
        llm = _PartLLM(
            plan=[_Resp(truncated), _Resp(truncated)], patterns=[_patterns_json()]
        )
        with pytest.raises(A2ValidationError) as exc:
            run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=2)
        assert "truncated_output" in exc.value.violations

    def test_truncation_retry_asks_for_shorter_output(self):
        """截断后的重试必须要求**压缩长度**，而不只是「重新输出」。"""
        profiles = [_profile()]
        truncated = _topics_json()[:-40]
        llm = _PartLLM(
            plan=[_Resp(truncated), _Resp(_topics_json())], patterns=[_patterns_json()]
        )
        run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=2)
        plan_calls = [c["prompt"] for c in llm.calls if c["kind"] == "plan"]
        assert "被截断" in plan_calls[1] and "压缩文字长度" in plan_calls[1]

    def test_json_parse_failure_keeps_raw_for_diagnosis(self):
        """解析彻底失败时必须带上原始响应，否则无法诊断。

        用**结构完整但语法非法**的输入（缺逗号）：结构不完整的情形
        会被截断检测先行拦下，走不到解析失败这条路。
        """
        profiles = [_profile()]
        # 结构完整（括号配对），但键未加引号 —— 本地修复无法安全处理。
        bad = '{"summary": "x", topics: []}'
        llm = _PartLLM(plan=[_Resp(bad), _Resp(bad)], patterns=[_patterns_json()])
        with pytest.raises(A2ValidationError) as exc:
            run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=2)
        assert exc.value.raw
        assert any("json_parse" in v for v in exc.value.violations)

    def test_max_tokens_explicitly_passed(self):
        profiles = [_profile()]
        llm = _PartLLM(plan=[_topics_json()], patterns=[_patterns_json()])
        run_a2(
            profiles,
            BRIEF,
            prompts=PROMPTS,
            llm_factory=_part_factory(llm),
            max_output_tokens=1234,
            max_attempts=1,
        )
        assert all(c["max_tokens"] == 1234 for c in llm.calls)
        assert len(llm.calls) == 3  # 规划 + 1 批详情 + patterns

    def test_evidence_outside_a1_union_is_violation(self):
        """⭐ 严格判据：A2 只能引用 A1 已给出的 evidence_refs 并集。"""
        profiles = [_profile()]  # 只有 n1#0 是 A1 给出的证据
        result = json.loads(_a2_json())
        result["topics"][0]["evidence_refs"] = ["n1#1"]  # 1 不是 A1 证据
        violations, _warnings = validate_synthesis(result, profiles)
        assert any("不在 A1 已给出的证据坐标内" in v for v in violations)

    def test_unknown_note_coordinate_is_violation(self):
        profiles = [_profile()]
        result = json.loads(_a2_json())
        result["topics"][0]["evidence_refs"] = ["zzz#0"]
        violations, _ = validate_synthesis(result, profiles)
        assert any("未参与分析的笔记" in v for v in violations)

    def test_malformed_coordinate_is_violation(self):
        profiles = [_profile()]
        result = json.loads(_a2_json())
        result["topics"][0]["evidence_refs"] = ["n1-0"]
        violations, _ = validate_synthesis(result, profiles)
        assert any("坐标格式非法" in v for v in violations)

    def test_merged_from_unknown_id_is_violation(self):
        profiles = [_profile()]
        result = json.loads(_a2_json())
        result["topics"][0]["merged_from"] = ["n1-t9"]
        result["topics"][0]["by_source"] = [{"note_id": "n1", "contribution": "c"}]
        violations, _ = validate_synthesis(result, profiles)
        assert any("不存在的 local_topic_id" in v for v in violations)

    def test_duplicate_merge_is_violation(self):
        profiles = [_profile()]
        result = json.loads(_a2_json())
        topic = dict(result["topics"][0])
        result["topics"] = [topic, dict(topic)]
        violations, _ = validate_synthesis(result, profiles)
        assert any("被重复合并" in v for v in violations)

    def test_by_source_missing_source_is_violation(self):
        profiles = [
            _profile("n1"),
            _profile("n2"),
        ]
        result = json.loads(_a2_json())
        result["topics"][0]["merged_from"] = ["n1-t1", "n2-t1"]
        result["topics"][0]["by_source"] = [{"note_id": "n1", "contribution": "c"}]
        violations, _ = validate_synthesis(result, profiles)
        assert any("by_source 缺少来源 n2" in v for v in violations)

    def test_missing_contract_field_is_violation(self):
        profiles = [_profile()]
        result = json.loads(_a2_json())
        result["summary"] = "   "
        violations, _ = validate_synthesis(result, profiles)
        assert any("summary" in v for v in violations)

    def test_anomaly_evidence_rebound_by_program(self):
        """⭐ 模型复述 A1 异常却换了坐标 ⇒ 程序改回该异常自带的坐标并记录。"""
        profiles = [_profile()]
        profiles[0]["anomalies"] = [{"description": "少数人强烈反对该说法", "evidence_refs": [2]}]
        profiles[0]["local_topics"][0]["evidence_refs"] = [0, 2]
        result = json.loads(_a2_json())
        result["notable_phenomena"] = [
            {
                "description": "少数人强烈反对该说法",
                "why_notable": "反例",
                "relevance": "adjacent",
                "evidence_refs": ["n1#0"],
            }
        ]
        llm = _PartLLM(
            [_topics_json()],
            [
                _patterns_json(
                    notable_phenomena=[
                        {
                            "description": "少数人强烈反对该说法",
                            "why_notable": "反例",
                            "relevance": "adjacent",
                            "evidence_refs": ["n1#0"],
                        }
                    ]
                )
            ],
        )
        out = run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=1)
        assert out["notable_phenomena"][0]["evidence_refs"] == ["n1#2"]
        assert out["corrections"] and out["corrections"][0]["to"] == ["n1#2"]

    def test_topic_stats_computed_by_program(self):
        profiles = [
            _profile(
                "n1",
                [
                    {
                        "local_topic_id": "n1-t1",
                        "name": "x",
                        "description": "",
                        "discussion_mode": [],
                        "comment_indices": [0, 1],
                        "evidence_refs": [0],
                    }
                ],
            ),
            _profile(
                "n2",
                [
                    {
                        "local_topic_id": "n2-t1",
                        "name": "y",
                        "description": "",
                        "discussion_mode": [],
                        "comment_indices": [1, 2],
                        "evidence_refs": [1],
                    }
                ],
            ),
        ]
        topics = [{"name": "merged", "merged_from": ["n1-t1", "n2-t1"]}]
        rows = topic_counts(topics, profiles)
        # n1 的 [0,1] 与 n2 的 [1,2]：坐标按 (note_id, index) 去重 ⇒ 4 条不重复
        assert rows[0] == {
            "name": "merged",
            "note_count": 2,
            "comment_count": 4,
            "merged_source_count": 2,
        }

    def test_side_note_ids_must_exist_in_profiles(self):
        """⭐ `sides[].note_ids` 是纯标识，不查就会被缩写的 ID 混过去。"""
        profiles = [_profile("n1")]
        result = json.loads(_a2_json())
        result["controversy_axes"] = [
            {
                "axis": "轴",
                "description": "d",
                "sides": [{"stance": "s", "note_ids": ["n1", "zzz"], "evidence_refs": []}],
                "relevance": "direct",
            }
        ]
        violations, _ = validate_synthesis(result, profiles)
        assert any("note_ids" in v and "zzz" in v for v in violations)
        assert not any("n1" in v for v in violations)

    def test_warning_when_evidence_from_unmerged_note(self):
        profiles = [_profile("n1"), _profile("n2")]
        result = json.loads(_a2_json())
        result["topics"][0]["merged_from"] = ["n1-t1"]
        result["topics"][0]["by_source"] = [{"note_id": "n1", "contribution": "c"}]
        result["topics"][0]["evidence_refs"] = ["n2#0"]
        violations, warnings = validate_synthesis(result, profiles)
        assert violations == []
        assert any("merged_from 未涉及" in w for w in warnings)

    def test_warning_when_single_source_interpretation_repeats_a1(self):
        """单来源议题的解释若与 A1 原描述高度相似 ⇒ 只提示，不判失败。"""
        profiles = [_profile()]
        result = json.loads(_a2_json())
        result["topics"][0]["merged_from"] = ["n1-t1"]
        result["topics"][0]["by_source"] = [{"note_id": "n1", "contribution": "c"}]
        a1_desc = profiles[0]["local_topics"][0]["description"]
        result["topics"][0]["interpretation"] = a1_desc
        violations, warnings = validate_synthesis(result, profiles)
        assert violations == []
        assert any("可能只是复述 A1" in w for w in warnings)

    def test_no_warning_when_single_source_interpretation_differs(self):
        """解释确实是 A2 层面的归纳时，不应产生该提示。"""
        profiles = [_profile()]
        result = json.loads(_a2_json())
        result["topics"][0]["merged_from"] = ["n1-t1"]
        result["topics"][0]["by_source"] = [{"note_id": "n1", "contribution": "c"}]
        result["topics"][0]["interpretation"] = "该来源内部在应对方式上存在分歧，且结论仅适用于此篇。"
        violations, warnings = validate_synthesis(result, profiles)
        assert violations == []
        assert not any("可能只是复述 A1" in w for w in warnings)

    def test_plan_violation_retries_once(self):
        profiles = [_profile()]
        dup = json.loads(_topics_json())
        dup["topics"] = [dict(dup["topics"][0]), dict(dup["topics"][0])]
        llm = _PartLLM(
            plan=[json.dumps(dup, ensure_ascii=False), _topics_json()],
            patterns=[_patterns_json()],
        )
        out = run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=2)
        assert len(out["topics"]) == 1
        plan_calls = [c["prompt"] for c in llm.calls if c["kind"] == "plan"]
        assert len(plan_calls) == 2
        assert "未通过校验" in plan_calls[1] and "被重复合并" in plan_calls[1]
        # patterns 那一路只调用一次：没有被牵连重跑
        assert len([c for c in llm.calls if c["kind"] == "patterns"]) == 1

    def test_batch_violation_retries_only_that_batch(self):
        """⭐ 某批校验违规 ⇒ 只重跑该批并回灌具体违规项，其它批不牵连。"""
        profiles = [_profile()]
        bad_batch = json.dumps(
            {
                "topics": [
                    {
                        "index": 0,
                        "description": "描述",
                        "relevance": "direct",
                        # 故意漏掉 merged_from 涉及的来源 n1
                        "by_source": [],
                        "interpretation": "解释",
                        "evidence_refs": ["n1#0"],
                        "counter_evidence_refs": [],
                    }
                ]
            },
            ensure_ascii=False,
        )
        llm = _PartLLM(
            plan=[_topics_json()],
            patterns=[_patterns_json()],
            batch=[bad_batch],
        )
        out = run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=2)
        assert len(out["topics"]) == 1
        batch_calls = [c["prompt"] for c in llm.calls if c["kind"] == "batch"]
        assert len(batch_calls) == 2
        assert "未通过校验" in batch_calls[1] and "by_source 缺少来源" in batch_calls[1]
        # patterns 那一路只调用一次：没有被牵连重跑
        assert len([c for c in llm.calls if c["kind"] == "patterns"]) == 1

    def test_batch_cannot_override_planned_merge(self):
        """⭐ 详情阶段擅自改 `merged_from`/`name` ⇒ 程序按规划覆盖，不采信模型。"""
        profiles = [_profile()]
        hijack = json.dumps(
            {
                "topics": [
                    {
                        "index": 0,
                        "name": "模型改的名字",
                        "merged_from": ["n1-t999"],
                        "description": "描述",
                        "relevance": "direct",
                        "by_source": [{"note_id": "n1", "contribution": "贡献"}],
                        "interpretation": "解释",
                        "evidence_refs": ["n1#0"],
                        "counter_evidence_refs": [],
                    }
                ]
            },
            ensure_ascii=False,
        )
        llm = _PartLLM(plan=[_topics_json()], patterns=[_patterns_json()], batch=[hijack])
        out = run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=1)
        assert out["topics"][0]["name"] == "跨篇议题"
        assert out["topics"][0]["merged_from"] == ["n1-t1"]

    def test_batches_split_by_actual_topic_count(self):
        """议题数超过单批上限时按实际数量分批，不设总数上限。"""
        many_locals = [
            {
                "local_topic_id": f"n1-t{i}",
                "name": f"局部{i}",
                "description": "",
                "discussion_mode": [],
                "comment_indices": [0],
                "evidence_refs": [0],
            }
            for i in range(1, 24)
        ]
        profiles = [_profile("n1", many_locals)]
        many = [{"name": f"议题{i}", "merged_from": [f"n1-t{i + 1}"]} for i in range(23)]
        llm = _PartLLM(
            plan=[_topics_json(topics=many)],
            patterns=[_patterns_json()],
        )
        out = run_a2(profiles, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), max_attempts=1)
        # 23 个议题 / 每批 10 ⇒ 3 批
        assert len([c for c in llm.calls if c["kind"] == "batch"]) == 3
        assert len(out["topics"]) == 23
        assert [t["name"] for t in out["topics"]] == [f"议题{i}" for i in range(23)]

    def test_no_profiles_raises(self):
        with pytest.raises(A2ValidationError):
            run_a2([], BRIEF, prompts=PROMPTS, llm_factory=_factory(_FakeLLM([])))


# ── 组合 ────────────────────────────────────────────────────────────────


class TestRunAStages:
    def test_a2_failure_keeps_a1(self):
        corpus = _corpus(_note("n1"))
        llm = _StageLLM(
            a1=[_a1_json([{"name": "t", "comment_indices": [0], "evidence_refs": [0]}])],
            plan=[_topics_json()],
            patterns=[_Resp(_patterns_json(), finish_reason="length")] * 2,
        )
        events: List[Dict[str, Any]] = []
        out = run_a_stages(
            corpus,
            BRIEF,
            prompts=PROMPTS,
            llm_factory=_part_factory(llm),
            concurrency=1,
            max_output_tokens=999,
            checkpoint=events.append,
        )
        assert out["ok"] is False
        assert out["a2"] is None
        assert out["a2_error"] and "finish_reason" in str(out["a2_error"])
        assert len(out["a1"]["profiles"]) == 1
        # A2 失败必须在检查点里可见（不能只有 A1 的事件）
        assert any(e["stage"] == "a2" and e["event"] == "error" for e in events)
        assert any(
            e["stage"] == "a2" and e["event"] == "start" and e["max_output_tokens"] == 999
            for e in events
        )
        assert {e.get("unit") for e in events if e["stage"] == "a2"} >= {
            "synthesis",
            "synthesis:topics:plan",
            "synthesis:patterns",
        }

    def test_success_path(self):
        corpus = _corpus(_note("n1"))
        llm = _StageLLM(
            a1=[_a1_json([{"name": "t", "comment_indices": [0], "evidence_refs": [0]}])],
            plan=[_topics_json()],
            patterns=[_patterns_json()],
        )
        out = run_a_stages(
            corpus, BRIEF, prompts=PROMPTS, llm_factory=_part_factory(llm), concurrency=1
        )
        assert out["ok"] is True
        assert out["a2"]["topics"][0]["name"] == "跨篇议题"
        assert out["coverage"]["notes"] == 1
        assert out["coverage"]["comments"] == 3

    def test_empty_a1_skips_a2(self):
        corpus = _corpus(_note("n1"))
        llm = _FakeLLM([RuntimeError("x"), RuntimeError("x")])
        out = run_a_stages(
            corpus, BRIEF, prompts=PROMPTS, llm_factory=_factory(llm), concurrency=1
        )
        assert out["ok"] is False
        assert out["a2"] is None
        assert len(llm.calls) == 2  # 只调了 A1 的两次尝试，没有 A2 调用


# ── 纯函数 ──────────────────────────────────────────────────────────────


class TestHelpers:
    def test_json_complete_accepts_valid(self):
        assert json_complete(_a2_json())
        assert json_complete('{"a": "含 } 括号的字符串", "b": [1, 2]}')

    def test_json_complete_rejects_truncated(self):
        assert not json_complete(_a2_json()[:-40])  # 字符串未闭合
        assert not json_complete('{"a": [1, 2')  # 括号未闭合
        assert not json_complete('{"a": 1}}')  # 多余闭合
        assert not json_complete('{"a": "x\\"}')  # 转义引号

    def test_parse_coord(self):
        assert parse_coord("n1#3") == ("n1", 3)
        assert parse_coord("n1#x") == ("n1", None)
        assert parse_coord("n1") == ("", None)
        assert parse_coord(None) == ("", None)

    def test_allowed_evidence_includes_anomalies(self):
        p = _profile()
        p["anomalies"] = [{"description": "d", "evidence_refs": [2]}]
        assert allowed_evidence([p]) == {"n1": {0, 2}}

    def test_profiles_block_excludes_comment_indices(self):
        block = profiles_block([_profile()])
        assert "comment_indices" not in block
        assert "n1-t1" in block

    def test_synthesis_prompt_has_note_count(self):
        prompt = synthesis_prompt(
            PROMPTS["insight_corpus_synthesis_prompt.txt"], [_profile(), _profile("n2")], BRIEF
        )
        assert "2" in prompt
