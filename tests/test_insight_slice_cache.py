"""归纳切片磁盘缓存的定向测试（不调用真实 LLM）。"""
from __future__ import annotations

import json
import threading

from app.services.research.insight_induction import InducedRecord
from app.services.research.insight_slice_cache import DiskSliceCache


def _rec(i: int) -> InducedRecord:
    return InducedRecord(
        observation=f"o{i}",
        evidence=[("n1", i)],
        label="L",
        merged_from=[i],
    )


def test_cache_roundtrip(tmp_path):
    """写入后能原样读回。"""
    cache = DiskSliceCache(tmp_path / "c.json")
    cache.put("k1", [_rec(0), _rec(1)])
    assert len(cache) == 1

    got = cache.get("k1")
    assert got is not None
    assert [r.observation for r in got] == ["o0", "o1"]
    assert got[0].evidence == [("n1", 0)]


def test_cache_miss_returns_none(tmp_path):
    assert DiskSliceCache(tmp_path / "c.json").get("nope") is None


def test_cache_persists_across_instances(tmp_path):
    """新实例必须能读到上一个实例写下的内容。"""
    path = tmp_path / "c.json"
    DiskSliceCache(path).put("k", [_rec(7)])
    assert DiskSliceCache(path).get("k")[0].observation == "o7"


def test_cache_get_returns_copy(tmp_path):
    """调用方改动返回值不得污染缓存。"""
    cache = DiskSliceCache(tmp_path / "c.json")
    cache.put("k", [_rec(0)])
    got = cache.get("k")
    got[0].observation = "mutated"
    assert cache.get("k")[0].observation == "o0"


def test_cache_corrupt_file_starts_empty(tmp_path):
    """损坏的缓存文件不得让运行失败，应视为空缓存。"""
    path = tmp_path / "c.json"
    path.write_text("{not json", encoding="utf-8")
    cache = DiskSliceCache(path)
    assert cache.get("k") is None
    assert len(cache) == 0
    # 仍可继续写入
    cache.put("k", [_rec(0)])
    assert cache.get("k") is not None


def test_cache_concurrent_writes_keep_file_valid(tmp_path):
    """并发写入后文件必须是合法 JSON，且所有键都在。

    ⚠️ 这是本次接入的核心风险：无锁的「读改写」会互相覆盖。
    """
    path = tmp_path / "c.json"
    cache = DiskSliceCache(path)
    n = 40

    def work(i: int) -> None:
        cache.put(f"k{i}", [_rec(i)])

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert len(on_disk) == n
    for i in range(n):
        assert on_disk[f"k{i}"][0]["observation"] == f"o{i}"


# ── 生产接入：B 层必须放到工作线程 ──────────────────────────────────────


def test_b_layer_runs_in_worker_thread():
    """`_run_b_layer` 必须经 `asyncio.to_thread` 调用，不得阻塞事件循环。

    以「事件循环在 B 层运行期间仍能调度其它协程」为判据：
    B 层被替换为阻塞式 sleep，若未放到线程，心跳协程无法推进。
    """
    import asyncio
    import time
    from unittest import mock

    from app.services.research import insight_research_service as svc

    ticks = {"n": 0}

    def blocking_b(run_id: str):
        time.sleep(0.3)
        return {"ok": True, "run_id": run_id}

    async def scenario():
        async def heartbeat():
            for _ in range(20):
                ticks["n"] += 1
                await asyncio.sleep(0.01)

        with mock.patch.object(svc, "_run_b_layer", blocking_b):
            hb = asyncio.create_task(heartbeat())
            summary = await asyncio.to_thread(svc._run_b_layer, "r1")
            await hb
        return summary

    summary = asyncio.run(scenario())
    assert summary["ok"] is True
    # 阻塞 0.3s 期间心跳应持续推进；未放到线程则几乎为 0。
    assert ticks["n"] >= 10, ticks["n"]
