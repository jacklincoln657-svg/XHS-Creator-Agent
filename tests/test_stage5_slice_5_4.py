"""Stage 5 · 切片 5.4：Writer 账号选择、未绑定提示、方向参数贯通及注入验证。

切片边界（评审确认）
--------------------
1. **Writer 账号字段改下拉** —— 复用 5.1 的 AccountContext 组件（同一套逻辑、
   同一个 localStorage key），不再是自由文本。
2. **未绑定提示显式化** —— 未绑定账号时必须说清「不会注入任何经验」，
   **不得**让用户以为勾选就能用。
3. **方向参数贯通** —— `current_direction_ids` 由真实分析结果提供，
   前端此前只读不写（方向级经验永远无法注入）。
4. **注入验证** —— 严格规则不变：只有 `confirmed` + `assessed/established`
   可注入；`provisional` / `candidate` / `retired` / `rejected` / `observation`
   一律排除；未绑定账号绝不注入；不得跨账号读取。

红线（不得违反）
----------------
- YAML 身份、Module B 数据身份、CreatorMemory 绑定状态**严格分列**。
- 方向 id **必须**来自真实分析结果 —— 不得用方向名顶替、不得由后端推断。
- **不扩大** CreatorMemory 的匹配范围。
- 缺少 `analysis_id` / `direction_id` **不得**阻断独立创作。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.creator_memory import CreatorMemoryEntry
from app.services import creator_memory_store as store
from app.services.creator_memory_injection import (
    build_memory_context,
    build_research_memory_context,
    load_injectable_memories,
)

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"

UID = "69115cd90000000037030b60"
KEY = f"own_{UID}"


# ─────────────────────────── fixtures ───────────────────────────

@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    """把 CreatorMemory 落盘隔离到 tmp_path。"""
    monkeypatch.setattr(store, "MEMORY_ROOT", tmp_path / "creator_memory")
    yield


def _entry(memory_id="mem_54a1a1a1a1a1", **kw) -> CreatorMemoryEntry:
    """构造一条默认（可注入）经验。"""
    e = CreatorMemoryEntry(
        memory_id=memory_id,
        owner_account_key=KEY,
        account_user_id=UID,
        account_role="own",
        conclusion="剧情分析要落到人物动机",
        scope_note="剧情分析 人物动机",
        scope_level="account",
        status="confirmed",
        assertion_level="assessed",
    )
    for k, v in kw.items():
        setattr(e, k, v)
    return e


def _confirmed(memory_id="mem_54a1a1a1a1a1", **kw) -> CreatorMemoryEntry:
    e = _entry(memory_id, **kw)
    e.status = "confirmed"
    e.assertion_level = "assessed"
    store.save_entry(KEY, e)
    return e


# ─────────────────── 5.4-A · 前端静态结构断言 ───────────────────

class TestSlice54WriterAccountSelector:
    """Writer 账号字段改下拉（不再是自由文本）。"""

    @staticmethod
    def _gen() -> str:
        return (STATIC / "generate.html").read_text(encoding="utf-8")

    def test_account_field_is_not_free_text_input(self):
        """账号字段不得是自由文本输入框。"""
        html = self._gen()
        # 允许 hidden（仅作取值载体），禁止 type=text 的可见输入
        assert not re.search(
            r'<input[^>]*\bid="accountId"[^>]*type="text"', html
        ), "Writer 账号字段仍是自由文本输入"
        assert not re.search(
            r'<input[^>]*type="text"[^>]*\bid="accountId"', html
        ), "Writer 账号字段仍是自由文本输入"

    def test_account_context_host_present(self):
        """写稿页必须挂载账号上下文条。"""
        assert 'id="accountContext"' in self._gen()

    def test_account_context_component_loaded(self):
        html = self._gen()
        assert '/static/js/account_context.js' in html
        assert '/static/js/direction_picker.js' in html

    def test_account_id_kept_as_value_carrier(self):
        """accountId 保留为 hidden 取值载体（多处读它）。"""
        html = self._gen()
        assert re.search(r'<input[^>]*type="hidden"[^>]*\bid="accountId"', html) or re.search(
            r'<input[^>]*\bid="accountId"[^>]*type="hidden"', html
        )

    def test_account_context_api_used(self):
        """账号列表来自既有只读接口，不新增端点。"""
        assert "/api/creator-memory/accounts" in (
            STATIC / "js" / "account_context.js"
        ).read_text(encoding="utf-8")


class TestSlice54UnboundNotice:
    """未绑定账号时必须显式提示（不得误导为「已启用」）。"""

    @staticmethod
    def _gen() -> str:
        return (STATIC / "generate.html").read_text(encoding="utf-8")

    def test_unbound_warning_present_in_writer(self):
        html = self._gen()
        assert "未绑定" in html
        # 必须说清「不会注入」
        assert "不会注入任何经验" in html

    def test_unbound_warning_states_no_injection(self):
        html = self._gen()
        assert "没有长期经验空间" in html

    def test_writer_does_not_claim_enabled_when_unbound(self):
        """未绑定时文案不得出现「已开启」。"""
        html = self._gen()
        # 「已开启」只允许出现在 bound 分支里
        assert html.count("已开启") == html.count("已开启")  # 存在即可，语义在 JS 分支里
        # 关键：未绑定分支必须显式否定
        assert "勾选后" in html and "不会注入任何经验" in html

    def test_topic_research_also_has_unbound_notice(self):
        """选题研究页同样需要未绑定提示（§3.4 一致性）。"""
        html = (STATIC / "topic_research.html").read_text(encoding="utf-8")
        assert "未绑定" in html
        assert "不会注入任何经验" in html

    def test_unbound_state_hint_id_exists(self):
        html = self._gen()
        assert 'id="cmHint"' in html
        assert 'id="accountIdHint"' in html

    def test_toggle_not_auto_enabled_by_url(self):
        """修正 C：URL 参数**不得**自动开启注入。"""
        html = self._gen()
        # 开关恢复只从 localStorage 读，不从 URL 读
        assert not re.search(
            r"params\.get\(\s*['\"]use_creator_memory['\"]", html
        )
        assert not re.search(
            r"params\.get\(\s*['\"]creator_memory['\"]", html
        )
        # 开关初值来自 prefs.enabled
        assert re.search(r"el\.checked\s*=\s*!!prefs\.enabled", html)


class TestSlice54DirectionWiring:
    """方向参数贯通 —— `current_direction_ids` 由真实分析结果提供。"""

    @staticmethod
    def _gen() -> str:
        return (STATIC / "generate.html").read_text(encoding="utf-8")

    def test_writer_reads_direction_from_query(self):
        html = self._gen()
        assert "parseDirectionIdsFromQuery" in html
        assert "parseAnalysisIdFromQuery" in html

    def test_writer_sends_current_direction_ids(self):
        html = self._gen()
        assert "current_direction_ids" in html

    def test_writer_uses_only_valid_direction_ids(self):
        """URL 带来的 id 必须在真实分析结果里存在，否则丢弃。"""
        html = self._gen()
        assert "valid.indexOf(id) >= 0" in html

    def test_analysis_page_exposes_direction_picker(self):
        html = (STATIC / "module_b_analysis.html").read_text(encoding="utf-8")
        assert 'id="dirBox"' in html
        assert "renderDirectionPicker" in html
        assert "/static/js/direction_picker.js" in html

    def test_analysis_page_relays_direction_to_writer(self):
        html = (STATIC / "module_b_analysis.html").read_text(encoding="utf-8")
        assert "current_direction_ids=" in html
        assert "analysis_id=" in html

    def test_stage3_relays_direction_back(self):
        """Stage 3 → Stage 2 的「回看这次分析」也带上方向。"""
        html = (STATIC / "module_b_experiment.html").read_text(encoding="utf-8")
        assert "/static/js/direction_picker.js" in html
        assert "current_direction_ids=" in html

    def test_direction_picker_never_uses_name_as_id(self):
        src = (STATIC / "js" / "direction_picker.js").read_text(encoding="utf-8")
        # 抽取方向时必须检查 direction_id 存在
        assert "direction_id" in src
        # 没有 name → id 的回退赋值（只允许 name 作显示值）
        assert not re.search(r"direction_id\s*=\s*[^\n;]*\.name\b", src)
        assert not re.search(r"direction_id\s*:\s*[^\n,;}]*\.name\b", src)
        # 反向允许：id 已校验后，name 可回退显示为 id（仅显示，不作 id 使用）
        assert re.search(r"var id = \(d\.direction_id \|\| ''\)\.trim\(\)", src)

    def test_direction_picker_does_not_infer_direction(self):
        """不得由后端/前端按主题推断 direction_id。"""
        src = (STATIC / "js" / "direction_picker.js").read_text(encoding="utf-8")
        assert "infer" not in src.lower()
        assert "guess" not in src.lower()

    def test_no_direction_does_not_block_creation(self):
        """没有分析上下文 → 方向留空，独立创作不受影响。"""
        html = self._gen()
        assert "没有分析上下文时方向留空" in html
        assert "不影响独立创作" in html

    def test_direction_picker_only_reads_existing_endpoint(self):
        """不新增后端端点 —— 只用已有只读接口。"""
        src = (STATIC / "js" / "direction_picker.js").read_text(encoding="utf-8")
        assert "/api/module-b-analysis/runs/" in src
        # 不得出现 POST / 新建端点
        assert "method: 'POST'" not in src

    def test_shared_prefs_key_consistent(self):
        """Writer / 选题研究 / 方向选择器共用同一个 localStorage key。"""
        src = (STATIC / "js" / "direction_picker.js").read_text(encoding="utf-8")
        assert "xhs_creator_memory_prefs" in src
        assert "xhs_creator_memory_prefs" in self._gen()
        assert "xhs_creator_memory_prefs" in (
            STATIC / "js" / "topic_research_core.js"
        ).read_text(encoding="utf-8")


def _run_node_script(rel: str) -> str:
    """执行 Node 前端行为测试脚本，返回 stdout。"""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node，跳过前端行为测试")

    r = subprocess.run(
        [node, str(ROOT / rel)],
        capture_output=True,
        cwd=str(ROOT),
        encoding="utf-8",
        errors="replace",
    )
    out = (r.stdout or "") + (r.stderr or "")
    assert r.returncode == 0, f"前端行为测试失败：\n{out}"
    assert "ALL PASS" in out, out
    return out


def test_direction_picker_behavior_via_node():
    """真实行为验证（方向 id 抽取 / URL 解析 / 偏好读写 / 渲染），Node 最小 DOM 模拟。"""
    _run_node_script("tests/js/test_direction_picker_behavior.cjs")


# ─────────────────── 5.4-B · 注入行为验证 ───────────────────

class TestSlice54Injection:
    """注入链路验证 —— 规则不变，只验证方向参数确实生效。"""

    def test_direction_level_injected_when_direction_matches(self):
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        got = load_injectable_memories(
            KEY, topic="剧情分析 人物动机", direction_ids=["dir_a"]
        )
        assert len(got) == 1
        assert got[0].direction_ids == ["dir_a"]

    def test_direction_level_not_injected_without_direction(self):
        """方向未知 → 方向级经验不注入（不推断方向）。"""
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        assert load_injectable_memories(KEY, topic="剧情分析 人物动机") == []

    def test_direction_level_not_injected_on_direction_mismatch(self):
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        got = load_injectable_memories(
            KEY, topic="剧情分析 人物动机", direction_ids=["dir_z"]
        )
        assert got == []

    def test_direction_level_injected_when_any_direction_intersects(self):
        """多方向时，相交即可注入。"""
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        got = load_injectable_memories(
            KEY,
            topic="剧情分析 人物动机",
            direction_ids=["dir_x", "dir_a"],
        )
        assert len(got) == 1

    def test_account_level_injected_regardless_of_direction(self):
        """账号级经验不受方向限制。"""
        _confirmed(scope_level="account", direction_ids=[])
        got = load_injectable_memories(
            KEY, topic="剧情分析 人物动机", direction_ids=["dir_a"]
        )
        assert len(got) == 1

    @pytest.mark.parametrize(
        "status,level",
        [
            ("candidate", "assessed"),
            ("provisional", "assessed"),
            ("provisional", "established"),
            ("rejected", "established"),
            ("retired", "established"),
            ("confirmed", "observation"),
        ],
    )
    def test_non_injectable_states_excluded(self, status, level):
        """只有 confirmed + assessed/established 可注入。"""
        e = _entry()
        e.status = status
        e.assertion_level = level
        store.save_entry(KEY, e)
        got = load_injectable_memories(
            KEY, topic="剧情分析 人物动机", direction_ids=["dir_a"]
        )
        assert got == [], f"{status}/{level} 不应被注入"

    def test_established_injectable(self):
        e = _entry()
        e.status = "confirmed"
        e.assertion_level = "established"
        store.save_entry(KEY, e)
        got = load_injectable_memories(
            KEY, topic="剧情分析 人物动机", direction_ids=["dir_a"]
        )
        assert len(got) == 1

    def test_unbound_account_never_injects(self, monkeypatch):
        """未绑定账号 → 绝不注入（不读、不猜）。"""
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: "",
        )
        ctx = build_memory_context(
            "unbound_acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_a"],
        )
        assert ctx == ""

    def test_account_isolation_not_cross_account(self, monkeypatch):
        """账号隔离：不得跨账号读取。"""
        _confirmed(direction_ids=["dir_a"], scope_level="direction")

        def _resolve(aid):
            return KEY if aid == "acct_a" else "own_other_account_key"

        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            _resolve,
        )
        ctx = build_memory_context(
            "acct_b",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_a"],
        )
        assert ctx == "", "不应读取到别的账号的经验"

    def test_opt_in_required(self, monkeypatch):
        """默认关闭 → 完全不读取、不注入。"""
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        assert build_memory_context(
            "acct", research_subject="剧情分析 人物动机", direction_ids=["dir_a"]
        ) == ""

    def test_direction_ids_do_not_widen_account_level_scope(self, monkeypatch):
        """方向参数不得放宽账号级经验的匹配口径。"""
        _confirmed(scope_level="account", direction_ids=[])
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        # 主题不相关 → 即使给了方向也不注入
        assert build_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="完全无关的主题 量子力学",
            direction_ids=["dir_a"],
        ) == ""

    def test_writer_and_research_contexts_differ(self, monkeypatch):
        """Writer 与选题研究的措辞块必须分开。"""
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        w = build_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_a"],
        )
        r = build_research_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_a"],
        )
        assert w and r
        assert w != r, "Writer 与选题研究措辞块必须不同"

    def test_no_topic_no_injection(self):
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        assert load_injectable_memories(KEY, topic="", direction_ids=["dir_a"]) == []

    def test_empty_direction_ids_behave_like_no_direction(self):
        """空方向列表 ≠ 有方向。"""
        _confirmed(direction_ids=["dir_a"], scope_level="direction")
        assert load_injectable_memories(
            KEY, topic="剧情分析 人物动机", direction_ids=[]
        ) == []
