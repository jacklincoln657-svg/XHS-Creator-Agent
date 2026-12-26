"""Stage 5 · 5.3 验收。

两个功能：
  A. 实验卡片原地「生成经验候选」（含幂等识别与失败重查）
  B. 首页轻量待办提示（四类独立 / 读取失败显式区分 / 不误归属）

不依赖浏览器；直接验证前端源码的关键行为与安全红线，
并驱动 Node 端最小 DOM 行为脚本。
"""
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
EXP_HTML = ROOT / "static" / "module_b_experiment.html"
INDEX_HTML = ROOT / "static" / "index.html"
TODO_JS = ROOT / "static" / "js" / "todo_bar.js"
MEM_HTML = ROOT / "static" / "creator_memory.html"

EXP_SRC = EXP_HTML.read_text(encoding="utf-8")
INDEX_SRC = INDEX_HTML.read_text(encoding="utf-8")
TODO_SRC = TODO_JS.read_text(encoding="utf-8")
MEM_SRC = MEM_HTML.read_text(encoding="utf-8")


def _run_node_script(rel: str):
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
    out = r.stdout or ""
    assert r.returncode == 0, f"前端行为测试失败：\n{out}\n{r.stderr}"
    assert "ALL PASS" in out, out


# ==================================================================
# A. 实验卡片「生成经验候选」
# ==================================================================

def test_todo_bar_behavior_via_node():
    """5.3 首页待办提示真实行为验证。"""
    _run_node_script("tests/js/test_todo_bar_behavior.cjs")


def test_experiment_candidate_behavior_via_node():
    """5.3 实验卡片生成候选真实行为验证（幂等 / 重查 / 会话内防重边界）。"""
    _run_node_script("tests/js/test_experiment_candidate_behavior.cjs")


def test_experiment_card_has_candidate_button():
    """实验卡片须提供原地「生成经验候选」按钮（不跳转 CreatorMemory）。"""
    assert 'data-act="make_candidate"' in EXP_SRC, "实验卡片缺少生成候选按钮"
    assert "生成经验候选" in EXP_SRC, "缺少按钮文案"
    assert "/static/creator_memory.html" in EXP_SRC, "缺少通往审核页的入口"


def test_candidate_button_disabled_immediately_on_click():
    """点击后必须**立即**置灰，防连续提交。"""
    assert "candidateState.busy[experimentId]" in EXP_SRC, "缺少 in-flight 防重标记"
    assert "btn.disabled = true;" in EXP_SRC, "点击后未立即置灰"
    assert "if (candidateState.busy[experimentId]) return;" in EXP_SRC, "缺少连续点击拦截"


def test_candidate_failure_triggers_recheck():
    """失败/超时必须重新检查是否已生成（服务端可能已写入）。"""
    assert "失败或超时" in EXP_SRC, "缺少失败重查逻辑说明"
    # 失败分支里必须重新拉取权威列表
    fail_branch = EXP_SRC.split("失败或超时", 1)[1]
    assert "refreshCandidateState()" in fail_branch, "失败后未重新检查候选列表"
    assert "candidateOf(experimentId)" in fail_branch, "失败后未比对已生成候选"


def test_candidate_already_done_blocks_resubmit():
    """已生成的实验再次点击不得重复提交。"""
    assert "btn._alreadyDone" in EXP_SRC, "缺少已生成标记校验"
    assert "if(btn._alreadyDone) return;" in EXP_SRC, "已生成仍可重复提交"


def test_candidate_frontend_never_sends_owner_account_key():
    """前端不得自行声明身份（owner_account_key / assertion_level）。"""
    body_block = EXP_SRC.split("const body = { experiment_id: experimentId };", 1)[1]
    body_block = body_block.split("let ok = false", 1)[0]
    assert "owner_account_key" not in body_block, "前端传了 owner_account_key"
    assert "assertion_level" not in body_block, "前端传了 assertion_level"


def test_candidate_unbound_account_states_session_only_limit():
    """账号未绑定时必须**明确声明**只能会话内防重，不得宣称全局防重。"""
    assert "只能防止本次页面内重复点击" in EXP_SRC, "未声明会话内防重边界"
    assert "刷新后无法识别历史候选" in EXP_SRC, "未声明刷新后无法识别"
    # 不得出现「刷新后仍能防重」之类的过度承诺
    for overclaim in ("刷新后仍防重", "刷新页面后仍能防重", "全局防重已解决"):
        assert overclaim not in EXP_SRC, f"出现过度承诺：{overclaim}"


def test_candidate_detection_uses_existing_readonly_api():
    """「已生成」识别必须使用已有只读接口（不新增端点）。"""
    assert "/api/creator-memory/entries" in EXP_SRC, "未使用已有只读接口"
    assert "sources" in EXP_SRC and "source_id" in EXP_SRC, "未按 experiment_id 匹配来源"
    assert "source_kind === 'experiment'" in EXP_SRC, "未限定 experiment 来源类型"


# ==================================================================
# B. 首页轻量待办提示
# ==================================================================

def test_homepage_has_todo_container():
    """首页须有待办容器。"""
    assert 'id="todoBar"' in INDEX_SRC, "首页缺少待办容器"
    assert "/static/js/todo_bar.js" in INDEX_SRC, "首页未引入待办脚本"


def test_todo_four_categories_are_distinct():
    """四类待办必须保持独立，名称不混同。"""
    for label in ("待审核经验", "需复核经验", "待评估实验", "待处理导入"):
        assert label in TODO_SRC, f"缺少待办类别：{label}"
    # 不得出现含义模糊的合并名
    assert "待处理经验" not in TODO_SRC, "出现了含义模糊的合并待办名"


def test_todo_maps_each_category_to_correct_status():
    """candidate → 待审核经验；provisional → 需复核经验。"""
    assert "status=candidate" in TODO_SRC, "待审核经验未按 candidate 过滤"
    assert "status=provisional" in TODO_SRC, "需复核经验未按 provisional 过滤"
    assert "status === 'in_progress'" in TODO_SRC, "待评估实验未按 in_progress 过滤"
    assert "orphan_count" in TODO_SRC, "待处理导入未统计 orphan"


def test_todo_failure_is_not_zero():
    """读取失败必须显示「暂不可获取」，不能算成 0。"""
    assert "暂不可获取" in TODO_SRC, "缺少「暂不可获取」状态"
    assert "res.error" in TODO_SRC, "未处理读取失败分支"
    # 渲染层：失败分支只出「暂不可获取」，不得出数字
    render_src = TODO_SRC.split("function render(", 1)[1]
    error_branch = render_src.split("if (res.error)", 1)[1].split("} else {", 1)[0]
    assert "todo-na" in error_branch, "读取失败时未显示「暂不可获取」"
    # 数字渲染用的是 todo-n + zero 类名；失败分支只允许 todo-na
    assert 'class="todo-n ' not in error_branch and 'class="todo-n"' not in error_branch, (
        "读取失败时仍渲染了数字"
    )
    assert ">0<" not in error_branch, "读取失败时出现了 0"


def test_todo_module_b_not_attributed_to_yaml_account():
    """Module B 的待办不得归属到当前 YAML 创作账号名下。"""
    exp_fn = TODO_SRC.split("function countPendingExperiments", 1)[1].split("function countImportOrphans", 1)[0]
    orphan_fn = TODO_SRC.split("function countImportOrphans", 1)[1].split("function aggregate", 1)[0]
    assert "account_id" not in exp_fn, "实验待办带上了账号归属"
    assert "account_id" not in orphan_fn, "导入待办带上了账号归属"
    # 入口链接也不应指向某个账号的过滤视图
    assert "/static/module_b_experiment.html" in TODO_SRC
    assert "/static/own_account.html" in TODO_SRC


def test_todo_uses_only_existing_readonly_apis():
    """不新增 pending-count 端点；只用已有只读接口。"""
    for url in (
        "/api/creator-memory/entries",
        "/api/module-b-experiments",
        "/api/own-account/datasets",
    ):
        assert url in TODO_SRC, f"未使用只读接口 {url}"
    assert "pending-count" not in TODO_SRC, "出现了新增的 pending-count 端点"
    assert "pending_count" not in TODO_SRC, "出现了新增的 pending_count 端点"


def test_todo_hides_module_when_nothing_pending():
    """无事项时首页不应出现空的待办模块（轻量，不做仪表盘）。"""
    assert "!anyPending && !anyError" in TODO_SRC, "无事项时未隐藏待办模块"
    assert "host.innerHTML = ''" in TODO_SRC, "未清空待办容器"


def test_todo_stays_lightweight():
    """待办必须是轻量提示：每类一行 + 一个入口，不是仪表盘。"""
    assert "todo-row" in TODO_SRC, "缺少轻量行样式"
    # 不得引入图表 / 复杂面板结构
    for heavy in ("<canvas", "<svg", "chart", "dashboard"):
        assert heavy not in TODO_SRC.lower(), f"待办模块引入了重结构：{heavy}"


def test_creator_memory_page_accepts_status_param():
    """首页待办入口须能把状态带进经验库页（直达对应待办）。"""
    assert "qp.get('status')" in MEM_SRC, "经验库页未支持 ?status= 定位"
    assert "$('statusSel').value = st" in MEM_SRC, "经验库页未应用状态参数"
    assert "creator_memory.html?status=candidate" in TODO_SRC, "待审核经验入口未带状态"
    assert "creator_memory.html?status=provisional" in TODO_SRC, "需复核经验入口未带状态"


def test_orphan_count_exposed_in_dataset_list():
    """待处理导入需能从前端一次读出（列表接口带 orphan_count）。"""
    store = (ROOT / "app" / "services" / "own_account_store.py").read_text(encoding="utf-8")
    assert '"orphan_count"' in store, "数据集列表接口未带 orphan_count"


def test_no_backend_dedup_added():
    """5.3 不得擅自修改 CreatorMemory 后端去重逻辑。"""
    candidates = (
        ROOT / "app" / "services" / "creator_memory_candidates.py"
    ).read_text(encoding="utf-8")
    # 不得引入按 experiment_id 去重 / 幂等键
    for bad in ("def exists_candidate_for_experiment", "idempotency_key", "seen_experiment_ids"):
        assert bad not in candidates, f"擅自新增了后端去重逻辑：{bad}"
    routes = (ROOT / "app" / "api" / "routes_creator_memory.py").read_text(encoding="utf-8")
    assert "def create_candidate_from_experiment" in routes, "候选生成端点结构被改动"
