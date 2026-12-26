"""Stage 5 · 5.1 账号上下文条前端验收。

不依赖浏览器；直接验证 account_context.js 的关键行为与安全红线。
"""
import pathlib
import re

import pytest

JS_PATH = pathlib.Path(__file__).resolve().parents[1] / "static" / "js" / "account_context.js"
JS = JS_PATH.read_text(encoding="utf-8")


def _strip_comments(src: str) -> str:
    """去掉块注释与行注释，只留真实代码。"""
    out = []
    in_block = False
    for ln in src.splitlines():
        s = ln.strip()
        if in_block:
            if s.endswith("*/"):
                in_block = False
            continue
        if s.startswith("/*"):
            if not s.endswith("*/"):
                in_block = True
            continue
        if s.startswith("//") or s.startswith("*"):
            continue
        out.append(ln)
    return "\n".join(out)


CODE = _strip_comments(JS)


@pytest.mark.parametrize(
    "name,needle",
    [
        ("账号切换写入 localStorage", "localStorage.setItem(STORAGE_KEY"),
        ("切换后广播事件", "dispatchEvent(new CustomEvent(EVENT"),
        ("外部可订阅事件名", "EVENT: EVENT"),
        ("onAccountChange 回调被调用", "opts.onAccountChange(sel.value)"),
        ("读取失败标记 accountsOk=false", "accountsOk = false"),
        ("读取失败显示暂不可获取", "暂不可获取"),
        ("未绑定显示未绑定", "CreatorMemory 未绑定"),
        ("已绑定显示已绑定", "CreatorMemory 已绑定"),
        ("无账号显示未选择", "未选择创作账号"),
        ("默认提供空选项文案", "默认无 YAML"),
        ("无效选择清空而非顶替", "不自动顶替"),
        ("支持 rail 点选变体", "variant === 'rail'"),
        ("绑定状态取自当前账号", "currentAccount()"),
        ("三类身份分列（账号行）", "创作账号"),
        ("三类身份分列（任务数据行）", "当前任务数据"),
        ("提供下一步动作行", "下一步"),
        ("读取失败时禁用下拉", "disabled"),
        ("账号列表只读不新增端点", "/api/creator-memory/accounts"),
    ],
)
def test_context_bar_contains(name: str, needle: str):
    assert needle in JS, f"账号上下文条缺少：{name}（{needle}）"


def test_no_dataset_stats_attached_to_yaml_account():
    """安全红线：组件不得把 Dataset/Analysis 统计挂到 YAML 创作账号下。

    5.0 实测已确认两者归属关系未经验证，合并会向用户呈现错误账号数据。
    """
    forbidden = re.findall(
        r"work_count|已匹配|篇作品|analysis_count|pending_count|orphan_count",
        CODE,
    )
    assert not forbidden, f"组件内出现 Dataset 统计归属逻辑：{forbidden}"


def test_account_identity_is_not_guessed():
    """不得按文件名或账号名猜测绑定关系（沿用 Stage 4 规则）。"""
    assert "owner_account_key" not in CODE, "前端不应自行解析或声明 owner_account_key"


def test_topic_research_persists_account_to_session():
    """选题研究页必须把 account_id 写进会话，否则注入链路不可达。"""
    tr = (
        pathlib.Path(__file__).resolve().parents[1] / "static" / "topic_research.html"
    ).read_text(encoding="utf-8")
    assert "account_id: acct || null" in tr, "createSession 未携带 account_id"
    assert "patchSession(sessionId, { account_id: accountId })" in tr, (
        "账号切换未同步回会话"
    )


def test_topic_research_has_account_entry():
    tr = (
        pathlib.Path(__file__).resolve().parents[1] / "static" / "topic_research.html"
    ).read_text(encoding="utf-8")
    assert 'id="accountContext"' in tr, "选题研究页缺少账号上下文条容器"
    assert "/static/js/account_context.js" in tr, "选题研究页未引入账号上下文条组件"


def test_context_bar_behavior_via_node():
    """真实行为验证（切换账号 → 落盘 → 广播 → 重绘），用 Node 最小 DOM 模拟。"""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node，跳过前端行为测试")

    root = pathlib.Path(__file__).resolve().parents[1]
    script = root / "tests" / "js" / "test_account_context_behavior.cjs"
    r = subprocess.run(
        [node, str(script)],
        capture_output=True,
        cwd=str(root),
        encoding="utf-8",
        errors="replace",
    )
    out = r.stdout or ""
    assert r.returncode == 0, f"前端行为测试失败：\n{out}\n{r.stderr}"
    assert "ALL PASS" in out, out


def _run_node_script(rel: str):
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node，跳过前端行为测试")

    root = pathlib.Path(__file__).resolve().parents[1]
    script = root / rel
    r = subprocess.run(
        [node, str(script)],
        capture_output=True,
        cwd=str(root),
        encoding="utf-8",
        errors="replace",
    )
    out = r.stdout or ""
    assert r.returncode == 0, f"前端行为测试失败：\n{out}\n{r.stderr}"
    assert "ALL PASS" in out, out


def test_analysis_selector_behavior_via_node():
    """5.2 分析选择器真实行为验证（载入 / 接力 / 失败兜底 / 空列表）。"""
    _run_node_script("tests/js/test_analysis_selector_behavior.cjs")


def test_stage1_to_stage2_relay_exists():
    """Stage 1 数据集列表须有「去分析」接力链接（消除手抄 dataset_id）。"""
    own = (
        pathlib.Path(__file__).resolve().parents[1] / "static" / "own_account.html"
    ).read_text(encoding="utf-8")
    assert "module_b_analysis.html?dataset_id=" in own, "Stage 1 缺少 Stage 2 接力链接"


def test_stage2_to_stage3_relay_exists():
    """Stage 2 分析页须能把 analysis_id 带到 Stage 3。"""
    ana = (
        pathlib.Path(__file__).resolve().parents[1] / "static" / "module_b_analysis.html"
    ).read_text(encoding="utf-8")
    assert "module_b_experiment.html?analysis_id=" in ana, "Stage 2 缺少 Stage 3 接力链接"


def test_stage3_has_analysis_selector_not_manual_only():
    """Stage 3 须提供分析下拉选择器（不再只靠手打 an_…）。"""
    exp = (
        pathlib.Path(__file__).resolve().parents[1] / "static" / "module_b_experiment.html"
    ).read_text(encoding="utf-8")
    assert 'id="aidSel"' in exp, "Stage 3 缺少分析选择器"
    assert "/api/module-b-analysis/runs" in exp, "分析选择器未使用已有只读接口"
    assert "手动输入分析 ID" in exp, "缺少手动输入兜底"
