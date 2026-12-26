"""B 层洞察编排的定向测试（不调用真实 LLM）。"""
from __future__ import annotations

import json

import pytest

from app.services.research import insight_pipeline as ip
from app.services.research.insight_corpus import CorpusNote, InsightCorpus


class _FakeResp:
    def __init__(self, content: str) -> None:
        self.content = content


class _FakeLLM:
    """按顺序返回预设 JSON，并记录每次调用的提示词。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.prompts = []

    def invoke(self, prompt: str):
        self.prompts.append(prompt)
        if not self._responses:
            raise AssertionError("unexpected extra LLM call")
        return _FakeResp(self._responses.pop(0))


def _factory(responses):
    llm = _FakeLLM(responses)
    return lambda: llm, llm


def _corpus(comments, note_id="n1", title="标题", body=""):
    return InsightCorpus(
        notes=[
            CorpusNote(
                note_id=note_id,
                url="https://example.com/n1",
                title=title,
                source_keyword="kw",
                comments=list(comments),
                body=body,
            )
        ]
    )


# ── 提取 ──────────────────────────────────────────────────────────────────


def test_extract_keeps_position_indices_across_batches():
    """分批不重新编号：第二批的索引必须接在第一篇的真实位置上。"""
    corpus = _corpus([f"评论{i}" for i in range(5)])
    llm_holder = {}

    def factory():
        return llm_holder["llm"]

    llm_holder["llm"] = _FakeLLM(
        [
            '{"insights": [{"observation": "A", "source_indices": [0, 1], "label": "L"}]}',
            '{"insights": [{"observation": "B", "source_indices": [4], "label": "L"}]}',
        ]
    )

    records, runs = ip.extract_leaf_records(
        corpus,
        batch_size=3,
        concurrency=1,
        llm_factory=factory,
        sleep=lambda _s: None,
    )

    assert [r.source_indices for r in records] == [[0, 1], [4]]
    assert [r.batch for r in records] == [0, 1]
    # 第二批的提示词里应出现真实编号 [3] [4]，而不是 [0] [1]
    assert "[3]" in llm_holder["llm"].prompts[1]
    assert "[4]" in llm_holder["llm"].prompts[1]
    assert runs[0].coverage.analyzed == 5
    assert runs[0].coverage.complete is True


def test_extract_failed_batch_is_recorded_not_silently_skipped():
    """失败批次必须进账本，且不伪装成已分析。"""
    corpus = _corpus(["c0", "c1"])
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(["not json at all"] * 3)

    records, runs = ip.extract_leaf_records(
        corpus,
        batch_size=2,
        concurrency=1,
        max_attempts=2,
        llm_factory=lambda: llm_holder["llm"],
        sleep=lambda _s: None,
    )

    assert records == []
    cov = runs[0].coverage
    assert cov.analyzed == 0
    assert cov.failed_comments == 2
    assert cov.complete is False
    cov.assert_balanced()


def test_extract_drops_records_when_all_indices_are_out_of_range():
    """全部索引越界 ⇒ 不产出零证据记录（部分越界仍保留合法索引）。"""
    corpus = _corpus(["c0", "c1"])
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(
        ['{"insights": [{"observation": "A", "source_indices": [99], "label": "L"}]}']
    )

    records, runs = ip.extract_leaf_records(
        corpus,
        batch_size=2,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: llm_holder["llm"],
        sleep=lambda _s: None,
    )

    assert records == []
    assert runs[0].coverage.analyzed == 2


def test_extract_keeps_valid_indices_and_records_rejected():
    """部分越界 ⇒ 保留合法索引，并把非法索引记入 `rejected_indices`。"""
    corpus = _corpus(["c0", "c1"])
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(
        [
            '{"insights": [{"observation": "A",'
            ' "source_indices": [0, 99], "label": "L"}]}'
        ]
    )

    records, _runs = ip.extract_leaf_records(
        corpus,
        batch_size=2,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: llm_holder["llm"],
        sleep=lambda _s: None,
    )

    assert len(records) == 1
    rec = records[0]
    assert rec.source_indices == [0]
    assert rec.support_count == 1
    assert rec.rejected_indices == [99]

def test_batch_size_above_analyzer_limit_is_rejected():
    """批大小超过分析器上限时直接报错。"""
    from app.services.research.insight_batch_analysis import BatchTooLargeError

    with pytest.raises(BatchTooLargeError):
        ip.extract_leaf_records(_corpus(["c0"]), batch_size=51)


def test_extract_concurrent_matches_serial_output():
    """并发提取的产出必须与串行**逐项一致**（顺序、账本、重试计数）。

    并发只应改变墙钟时间：批次互不重叠，合并顺序由作业表固定。
    """
    comments = [f"评论{i}" for i in range(12)]

    def make_llm():
        """每个批次按自己收到的编号回答，与调用顺序无关。"""

        class _EchoLLM:
            def __init__(self) -> None:
                self.calls = 0

            def invoke(self, prompt: str):
                self.calls += 1
                # 从提示词里取出本批的真实编号，回一条使用首个编号的记录
                import re

                nums = sorted({int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)})
                body = '{"insights": [{"observation": "O%s", "source_indices": [%d], "label": "L"}]}'
                return _FakeResp(body % (nums[0], nums[0]))

        return _EchoLLM()

    def run(concurrency: int):
        llm = make_llm()
        return ip.extract_leaf_records(
            _corpus(comments),
            batch_size=3,
            concurrency=concurrency,
            llm_factory=lambda: llm,
            sleep=lambda _s: None,
        )

    serial_records, serial_runs = run(1)
    conc_records, conc_runs = run(4)

    assert [(r.source_indices, r.batch, r.observation) for r in conc_records] == [
        (r.source_indices, r.batch, r.observation) for r in serial_records
    ]
    assert [r.batch for r in conc_records] == [0, 1, 2, 3]
    assert [c.to_dict() for c in [x.coverage for x in conc_runs]] == [
        c.to_dict() for c in [x.coverage for x in serial_runs]
    ]
    assert conc_runs[0].coverage.complete is True
    conc_runs[0].coverage.assert_balanced()


def test_extract_concurrent_retry_counts_do_not_race():
    """并发下重试次数必须按批独立累计，不能互相覆盖。"""
    corpus = _corpus([f"c{i}" for i in range(6)])

    class _FlakyLLM:
        """前两次调用返回坏 JSON，之后返回合法结果。"""

        def __init__(self) -> None:
            self.n = 0
            self.lock = __import__("threading").Lock()

        def invoke(self, prompt: str):
            import re

            nums = sorted({int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)})
            with self.lock:
                self.n += 1
                bad = self.n <= 2
            if bad:
                return _FakeResp("not json")
            return _FakeResp(
                '{"insights": [{"observation": "O", "source_indices": [%d], "label": "L"}]}'
                % nums[0]
            )

    llm = _FlakyLLM()
    _records, runs = ip.extract_leaf_records(
        corpus,
        batch_size=2,
        concurrency=3,
        max_attempts=3,
        llm_factory=lambda: llm,
        sleep=lambda _s: None,
    )

    cov = runs[0].coverage
    # 两次坏响应各自触发一次重试
    assert cov.retries == 2
    cov.assert_balanced()


def test_extract_concurrent_matches_serial_output():
    """并发提取的产出必须与串行**逐项一致**（顺序、账本、重试计数）。

    并发只应改变墙钟时间：批次互不重叠，合并顺序由作业表固定。
    """
    comments = [f"评论{i}" for i in range(12)]

    def make_llm():
        """每个批次按自己收到的编号回答，与调用顺序无关。"""

        class _EchoLLM:
            def __init__(self) -> None:
                self.calls = 0

            def invoke(self, prompt: str):
                self.calls += 1
                # 从提示词里取出本批的真实编号，回一条使用首个编号的记录
                import re

                nums = sorted({int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)})
                body = '{"insights": [{"observation": "O%s", "source_indices": [%d], "label": "L"}]}'
                return _FakeResp(body % (nums[0], nums[0]))

        return _EchoLLM()

    def run(concurrency: int):
        llm = make_llm()
        return ip.extract_leaf_records(
            _corpus(comments),
            batch_size=3,
            concurrency=concurrency,
            llm_factory=lambda: llm,
            sleep=lambda _s: None,
        )

    serial_records, serial_runs = run(1)
    conc_records, conc_runs = run(4)

    assert [(r.source_indices, r.batch, r.observation) for r in conc_records] == [
        (r.source_indices, r.batch, r.observation) for r in serial_records
    ]
    assert [r.batch for r in conc_records] == [0, 1, 2, 3]
    assert [c.to_dict() for c in [x.coverage for x in conc_runs]] == [
        c.to_dict() for c in [x.coverage for x in serial_runs]
    ]
    assert conc_runs[0].coverage.complete is True
    conc_runs[0].coverage.assert_balanced()


def test_extract_concurrent_retry_counts_do_not_race():
    """并发下重试次数必须按批独立累计，不能互相覆盖。"""
    corpus = _corpus([f"c{i}" for i in range(6)])

    class _FlakyLLM:
        """前两次调用返回坏 JSON，之后返回合法结果。"""

        def __init__(self) -> None:
            self.n = 0
            self.lock = __import__("threading").Lock()

        def invoke(self, prompt: str):
            import re

            nums = sorted({int(m) for m in re.findall(r"^\[(\d+)\]", prompt, re.M)})
            with self.lock:
                self.n += 1
                bad = self.n <= 2
            if bad:
                return _FakeResp("not json")
            return _FakeResp(
                '{"insights": [{"observation": "O", "source_indices": [%d], "label": "L"}]}'
                % nums[0]
            )

    llm = _FlakyLLM()
    _records, runs = ip.extract_leaf_records(
        corpus,
        batch_size=2,
        concurrency=3,
        max_attempts=3,
        llm_factory=lambda: llm,
        sleep=lambda _s: None,
    )

    cov = runs[0].coverage
    # 两次坏响应各自触发一次重试
    assert cov.retries == 2
    cov.assert_balanced()


# ── 综合（synthesis） ────────────────────────────────────────────────────


def _prompt_record_count(prompt: str) -> int:
    import re

    return len(re.findall(r"^\[\d+\] observation=", prompt, re.M))


def _prompt_evidence(prompt: str):
    """从提示词里取出本批真实引用的 (note_id, index)，按出现顺序去重。"""
    import re

    seen = []
    for n, i in re.findall(r"^\s+- \(([^,]+), (\d+)\)", prompt, re.M):
        key = (n.strip(), int(i))
        if key not in seen:
            seen.append(key)
    return seen


def _whole_slice_json(prompt: str) -> str:
    """把整批合并成一条记录，证据用批里真实出现的坐标。"""
    ev = _prompt_evidence(prompt)
    n = _prompt_record_count(prompt)
    return json.dumps(
        {
            "insights": [
                {
                    "observation": "all",
                    "label": "L",
                    "evidence": [{"note_id": a, "index": b} for a, b in ev],
                    "merged_from": list(range(n)),
                    "relation": "merged",
                }
            ]
        },
        ensure_ascii=False,
    )


def _leaf_n(n: int):
    return [
        ip.InducedRecord(observation=f"o{i}", evidence=[("n1", i)], label="L")
        for i in range(n)
    ]


def _synth_llm(body: str):
    """返回一个固定输出的 LLM（综合阶段只调一次/批）。"""
    return _FakeLLM([body] * 8)


def test_synthesis_rejects_evidence_not_in_inputs():
    """证据凭空增加必须被校验拦下并隔离该批。"""
    leaf = [
        ip.InducedRecord(observation="o1", evidence=[("n1", 0)], label="L"),
        ip.InducedRecord(observation="o2", evidence=[("n1", 1)], label="L"),
    ]
    lookup = {("n1", 0): "c0", ("n1", 1): "c1"}

    bad = (
        '{"insights": [{"observation": "x", "label": "L",'
        ' "evidence": [{"note_id": "n1", "index": 0}, {"note_id": "n1", "index": 9}],'
        ' "merged_from": [0, 1], "relation": "merged"}]}'
    )

    merged, metrics = ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=10,
        concurrency=1,
        max_attempts=2,
        llm_factory=lambda: _synth_llm(bad),
        sleep=lambda _s: None,
    )

    assert merged == []
    assert metrics["failed_batches"] == 1


def test_synthesis_does_not_require_full_mapping_closure():
    """只认领部分输入是**合法**的：未认领的记录以原始形式保留。"""
    leaf = [
        ip.InducedRecord(observation="o1", evidence=[("n1", 0)], label="L"),
        ip.InducedRecord(observation="o2", evidence=[("n1", 1)], label="L"),
    ]
    lookup = {("n1", 0): "c0", ("n1", 1): "c1"}

    # 只认领输入 0 → 旧契约下会被判为「映射不闭合」
    partial = (
        '{"insights": [{"observation": "x", "label": "L",'
        ' "evidence": [{"note_id": "n1", "index": 0}],'
        ' "merged_from": [0], "relation": "merged"}]}'
    )

    merged, metrics = ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=10,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: _synth_llm(partial),
        sleep=lambda _s: None,
    )

    assert len(merged) == 1
    assert metrics["failed_batches"] == 0


def test_synthesis_accepts_empty_output():
    """一批可以产出 0 条综合记录：没有新理解就是合格结果。"""
    leaf = [
        ip.InducedRecord(observation="o1", evidence=[("n1", 0)], label="L"),
        ip.InducedRecord(observation="o2", evidence=[("n1", 1)], label="L"),
    ]
    lookup = {("n1", 0): "c0", ("n1", 1): "c1"}

    merged, metrics = ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=10,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: _synth_llm('{"insights": []}'),
        sleep=lambda _s: None,
    )

    assert merged == []
    assert metrics["failed_batches"] == 0
    assert metrics["batches_without_output"] == 1


def test_synthesis_out_of_range_merged_from_fails():
    """`merged_from` 越界 ⇒ 该批失败，不得当成成功。"""
    leaf = [
        ip.InducedRecord(observation="o1", evidence=[("n1", 0)], label="L"),
    ]
    lookup = {("n1", 0): "c0"}

    oob = (
        '{"insights": [{"observation": "x", "label": "L",'
        ' "evidence": [{"note_id": "n1", "index": 0}],'
        ' "merged_from": [0, 7], "relation": "merged"}]}'
    )

    merged, metrics = ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=10,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: _synth_llm(oob),
        sleep=lambda _s: None,
    )

    assert merged == []
    assert metrics["failed_batches"] == 1
    # 失败批次**不得**被算成「零产出」：那是完全不同的结果
    assert metrics["batches_without_output"] == 0


def test_synthesis_remaps_merged_from_to_global_index():
    """第 2 批的批内下标必须加上偏移，指回**全局**原始记录。"""
    leaf = [
        ip.InducedRecord(observation=f"o{i}", evidence=[("n1", i)], label="L")
        for i in range(4)
    ]
    lookup = {("n1", i): f"c{i}" for i in range(4)}

    class _Echo:
        """按提示词里真实出现的记录作答，避免凭空引用证据。"""

        def invoke(self, prompt: str):
            return _FakeResp(_whole_slice_json(prompt))

    merged, _metrics = ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=2,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: _Echo(),
        sleep=lambda _s: None,
    )

    # 每批一条：第 1 批 base=0，第 2 批 base=2
    assert [r.merged_from for r in merged] == [[0, 1], [2, 3]]
    assert all(r.kind == "synthesis" for r in merged)


def test_synthesis_failure_does_not_discard_other_batches():
    """一批失败不得丢掉其他批的成功结果。"""
    leaf = [
        ip.InducedRecord(observation=f"o{i}", evidence=[("n1", i)], label="L")
        for i in range(4)
    ]
    lookup = {("n1", i): f"c{i}" for i in range(4)}

    ok = (
        '{"insights": [{"observation": "x", "label": "L",'
        ' "evidence": [{"note_id": "n1", "index": 0}],'
        ' "merged_from": [0], "relation": "merged"}]}'
    )
    bad = (
        '{"insights": [{"observation": "y", "label": "L",'
        ' "evidence": [{"note_id": "n1", "index": 99}],'
        ' "merged_from": [0], "relation": "merged"}]}'
    )

    merged, metrics = ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=2,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: _FakeLLM([ok, bad]),
        sleep=lambda _s: None,
    )

    assert len(merged) == 1
    assert metrics["failed_batches"] == 1


# ── 缓存 ──────────────────────────────────────────────────────────────────


def test_cache_prevents_second_llm_call():
    """缓存命中时不得再调模型。"""
    leaf = [
        ip.InducedRecord(observation="o1", evidence=[("n1", 0)], label="L"),
        ip.InducedRecord(observation="o2", evidence=[("n1", 1)], label="L"),
    ]
    lookup = {("n1", 0): "c0", ("n1", 1): "c1"}
    store = {}

    good = (
        '{"insights": [{"observation": "x", "label": "L",'
        ' "evidence": [{"note_id": "n1", "index": 0}, {"note_id": "n1", "index": 1}],'
        ' "merged_from": [0, 1], "relation": "merged"}]}'
    )

    def cache_get(key):
        return store.get(key)

    def cache_put(key, outs):
        store[key] = list(outs)

    llm_holder = {}
    llm_holder["llm"] = _FakeLLM([good])

    # 第一次：调模型并写缓存
    ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=10,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: llm_holder["llm"],
        cache_get=cache_get,
        cache_put=cache_put,
        sleep=lambda _s: None,
    )
    assert len(store) == 1
    assert llm_holder["llm"]._responses == []

    # 第二次：同一输入必须命中缓存，不再消耗模型调用
    _merged, metrics = ip.synthesize_insights(
        leaf,
        lookup,
        batch_limit=10,
        concurrency=1,
        max_attempts=1,
        llm_factory=lambda: llm_holder["llm"],
        cache_get=cache_get,
        cache_put=cache_put,
        sleep=lambda _s: None,
    )
    assert metrics["failed_batches"] == 0
    assert metrics["batch_log"][0]["cache_hit"] is True


# ── 边界：不依赖 comment_analyzer ─────────────────────────────────────────


def test_pipeline_does_not_use_comment_analyzer():
    """编排层不得**调用** `comment_analyzer` 的分析函数。

    ⚠️ 允许 `from ... comment_analyzer import build_comment_llm`（统一的客户端工厂），
    禁止的是 `analyze_comments` / `_normalize_comments`。
    ⚠️ 只查 import 与调用，不查说明文字 —— 文档里提到函数名是允许的
    （它恰恰是在说明「本链路不经过它」）。
    """
    import inspect

    src = inspect.getsource(ip)
    forbidden = ("analyze_comments", "_normalize_comments")

    import_lines = [
        line.strip()
        for line in src.splitlines()
        if line.strip().startswith(("import ", "from "))
    ]
    for line in import_lines:
        assert not any(name in line for name in forbidden), line

    code_lines = [
        line for line in src.splitlines() if not line.strip().startswith("#")
    ]
    assert not any("analyze_comments(" in line for line in code_lines)
    assert not any("_normalize_comments(" in line for line in code_lines)


def test_pipeline_reuses_shared_llm_factory(monkeypatch):
    """D1：默认客户端必须复用 `comment_analyzer.build_comment_llm`，且为单例。"""
    import inspect

    import app.services.comment.comment_analyzer as ca

    src = inspect.getsource(ip._default_llm_factory)
    assert "build_comment_llm" in src
    # 不得自己拼 ChatOpenAI 参数（避免第二套模型配置）
    assert "ChatOpenAI(" not in src

    created = []

    def fake_build(*, temperature=0.2):
        created.append(temperature)
        return object()

    monkeypatch.setattr(ca, "build_comment_llm", fake_build)
    monkeypatch.setattr(ip, "_DEFAULT_LLM_HOLDER", {})

    first = ip._default_llm_factory()
    second = ip._default_llm_factory()

    assert first is second          # 单例
    assert len(created) == 1        # 只建一次
    assert created[0] == ip.TEMPERATURE


def test_prompts_exist_in_app_prompts():
    """提示词模板必须位于 app/prompts 而非 experiments。"""
    for name in (ip.EXTRACT_PROMPT_FILE, ip.SYNTHESIS_PROMPT_FILE):
        assert (ip._PROMPT_DIR / name).is_file()
        assert len(ip.prompt_sha(name)) == 12


# ── 正文（评论的语境）────────────────────────────────────────────────────


def test_extract_prompt_includes_note_body():
    """正文必须进入提取 prompt（评论脱离原文常常无法理解）。"""
    corpus = _corpus([f"评论{i}" for i in range(3)], body="我用三年从120斤减到95斤")
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(['{"insights": []}'])

    ip.extract_leaf_records(
        corpus, batch_size=10, llm_factory=lambda: llm_holder["llm"]
    )
    prompt = llm_holder["llm"].prompts[0]
    assert "我用三年从120斤减到95斤" in prompt


def test_extract_prompt_marks_missing_body_without_fake_content():
    """正文为空 ⇒ 只给明确占位，不伪造正文。"""
    corpus = _corpus(["c0"])
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(['{"insights": []}'])

    ip.extract_leaf_records(
        corpus, batch_size=10, llm_factory=lambda: llm_holder["llm"]
    )
    prompt = llm_holder["llm"].prompts[0]
    assert "（未提供正文）" in prompt


def test_extract_body_is_truncated_per_note():
    """截断是**单篇内**上限：超出部分不进 prompt，但标题/评论仍在。"""
    long_body = "正" * (ip.BODY_PROMPT_MAX_CHARS + 500)
    corpus = _corpus(["c0"], body=long_body)
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(['{"insights": []}'])

    ip.extract_leaf_records(
        corpus, batch_size=10, llm_factory=lambda: llm_holder["llm"]
    )
    prompt = llm_holder["llm"].prompts[0]
    assert "正" * ip.BODY_PROMPT_MAX_CHARS in prompt
    assert "正" * (ip.BODY_PROMPT_MAX_CHARS + 1) not in prompt


def test_extract_body_not_shared_across_notes():
    """每篇注入自己的正文，不串篇、不共享额度。"""
    corpus = InsightCorpus(
        notes=[
            CorpusNote(
                note_id="n1", url="u1", title="t1", source_keyword="k",
                comments=["a0"], body="正文一",
            ),
            CorpusNote(
                note_id="n2", url="u2", title="t2", source_keyword="k",
                comments=["b0"], body="正文二",
            ),
        ]
    )
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(['{"insights": []}', '{"insights": []}'])

    ip.extract_leaf_records(
        corpus, batch_size=10, concurrency=1, llm_factory=lambda: llm_holder["llm"]
    )
    p1, p2 = llm_holder["llm"].prompts
    assert "正文一" in p1 and "正文二" not in p1
    assert "正文二" in p2 and "正文一" not in p2


# ── 入口 ──────────────────────────────────────────────────────────────────


def test_run_induction_returns_complete_result_and_no_paths():
    """入口返回对象不得包含存储路径字段。"""
    corpus = _corpus(["c0", "c1"])
    llm_holder = {}
    llm_holder["llm"] = _FakeLLM(
        [
            '{"insights": [{"observation": "A", "source_indices": [0, 1], "label": "L"}]}',
        ]
    )

    result = ip.run_induction(
        corpus,
        batch_size=10,
        concurrency=1,
        llm_factory=lambda: llm_holder["llm"],
        sleep=lambda _s: None,
    )

    assert result.summary["corpus_comments"] == 2
    assert result.summary["leaf_records"] == 1
    payload = result.to_dict()
    assert set(payload) == {
        "leaf_records",
        "final_records",
        "layers",
        "isolated",
        "ledger",
        "summary",
    }
    # 不得出现任何文件路径
    assert "out_dir" not in str(payload)
    assert "path" not in payload


# ── 入口：原始记录保留 + 综合增量 ────────────────────────────────────────


class _SynthAllLLM:
    """提取：每条评论一条原始记录；综合：把一批合并成一条。"""

    def invoke(self, prompt: str):
        import re

        if "merged_from" in prompt:
            return _FakeResp(_whole_slice_json(prompt))
        idx = [int(i) for i in re.findall(r"^\[(\d+)\]", prompt, re.M)]
        if not idx:
            return _FakeResp('{"insights": []}')
        body = [
            {"observation": f"o{i}", "source_indices": [i], "label": "L"} for i in idx
        ]
        return _FakeResp(json.dumps({"insights": body}, ensure_ascii=False))


class _SynthNoneLLM:
    """提取：每条评论一条原始记录；综合：永远没有新理解。"""

    def invoke(self, prompt: str):
        import re

        if "merged_from" in prompt:
            return _FakeResp('{"insights": []}')
        idx = [int(i) for i in re.findall(r"^\[(\d+)\]", prompt, re.M)]
        if not idx:
            return _FakeResp('{"insights": []}')
        body = [
            {"observation": f"o{i}", "source_indices": [i], "label": "L"} for i in idx
        ]
        return _FakeResp(json.dumps({"insights": body}, ensure_ascii=False))


def _run(corpus, llm, **kw):
    return ip.run_induction(
        corpus,
        batch_size=10,
        concurrency=1,
        llm_factory=lambda: llm,
        sleep=lambda _s: None,
        **kw,
    )


def test_original_records_are_structurally_preserved():
    """原始记录必须**原样**保留：文本、证据、顺序都不经 LLM 改写。"""
    corpus = _corpus([f"c{i}" for i in range(6)])
    result = _run(corpus, _SynthAllLLM())

    originals = [r for r in result.final_records if r.kind == "original"]
    assert len(originals) == len(result.leaf_records) == 6
    for before, after in zip(result.leaf_records, originals):
        assert after.observation == before.observation
        assert after.evidence == before.evidence
        assert after.label == before.label
    # 原始记录在前，综合记录在后
    kinds = [r.kind for r in result.final_records]
    assert kinds == ["original"] * 6 + ["synthesis"] * (len(kinds) - 6)


def test_zero_synthesis_still_keeps_all_originals():
    """综合产出 0 条是合格结果：原始记录一条都不能少。"""
    corpus = _corpus([f"c{i}" for i in range(6)])
    result = _run(corpus, _SynthNoneLLM())

    assert result.synthesis_records == []
    assert len(result.final_records) == 6
    assert all(r.kind == "original" for r in result.final_records)
    assert result.summary["synthesis_records"] == 0
    assert result.summary["synthesis_batches_without_output"] == 1


def test_synthesis_records_are_added_not_replacing():
    """有综合时：最终数 = 原始数 + 综合数。"""
    corpus = _corpus([f"c{i}" for i in range(6)])
    result = _run(corpus, _SynthAllLLM(), batch_limit=3)

    assert len(result.final_records) == 6 + len(result.synthesis_records)
    assert len(result.synthesis_records) == 2  # 两批，各一条


def test_run_induction_has_no_layer_budget_fields():
    """综合契约下不应再有分层停止原因字段。"""
    corpus = _corpus([f"c{i}" for i in range(6)])
    result = _run(corpus, _SynthAllLLM())

    summary = result.summary
    assert "stop_reason" not in summary
    assert "layers_run" not in summary
    assert "converged" not in summary
    assert "max_layers" not in summary


def test_conflicting_views_are_not_flattened():
    """冲突观点：原始记录都保留，不得被「调和」成一条。"""

    class _ConflictLLM:
        def invoke(self, prompt: str):
            import re

            if "merged_from" in prompt:
                return _FakeResp(
                    '{"insights": [{"observation": "两派各有前提", "label": "L",'
                    ' "evidence": [{"note_id": "n1", "index": 0},'
                    ' {"note_id": "n1", "index": 1}],'
                    ' "merged_from": [0, 1], "relation": "conflict",'
                    ' "distinction": "A 在有 X 时成立，B 在无 X 时成立"}]}'
                )
            idx = [int(i) for i in re.findall(r"^\[(\d+)\]", prompt, re.M)]
            body = [
                {"observation": f"o{i}", "source_indices": [i], "label": "L"}
                for i in idx
            ]
            return _FakeResp(json.dumps({"insights": body}, ensure_ascii=False))

    corpus = _corpus(["赞成", "反对"])
    result = _run(corpus, _ConflictLLM())

    originals = [r.observation for r in result.final_records if r.kind == "original"]
    assert originals == ["o0", "o1"]  # 两派都在，没有被合并掉
    synth = [r for r in result.final_records if r.kind == "synthesis"]
    assert len(synth) == 1
    assert synth[0].relation == "conflict"
    assert synth[0].distinction
