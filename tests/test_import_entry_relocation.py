"""后台数据导入入口归位 + 必要格式兼容。

**背景**：四个模块职责错位 —— 后台数据导入（CSV/XLSX）原本挂在
「账号内容分析（Agent 用）」页，但后端导入 API 实际属于 own_account
（个人用侧）。本次把导入入口、待确认归属处理界面迁到「个人用」页。

**本次固化**（只覆盖本次改动相关行为）：

1. 入口归位：导入 UI 只在 `own_account.html`，`module_b_analysis.html` 不再有。
2. 待办闭环：待办栏跳转必须带 dataset_id，落到能处理该待办的页面。
3. CSV / XLSX 来源声明：两条路径**默认均为 synthetic**（防误用护栏），
   用户显式勾选才声明真实来源；CSV 用 `creator_export_unverified`
   （真实导出文件的字段映射尚未验证），XLSX 用 `creator_export`；
   路由层对 `declared_origin` 做**白名单校验**，非法值返回 4xx。
4. `stat_window` 日期区间兼容：观察时长可从日期区间推断（口径=含首尾）。

**明确不做**：不改分析算法 / 提示词 / 门槛 / 可比性判据阈值。
"""

from __future__ import annotations

import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"

OWN_SRC = (STATIC / "own_account.html").read_text(encoding="utf-8")
MB_SRC = (STATIC / "module_b_analysis.html").read_text(encoding="utf-8")
TODO_SRC = (STATIC / "js" / "todo_bar.js").read_text(encoding="utf-8")


# ==================================================================
# 1. 导入入口归位
# ==================================================================


def test_import_ui_lives_on_own_account_page():
    """导入入口（CSV / XLSX / 待确认归属）必须在「个人用」页。"""
    for marker in (
        'id="csvFile"',
        'id="csvPreviewBtn"',
        'id="csvConfirmBtn"',
        'id="xlsxPath"',
        'id="xlsxPreviewBtn"',
        'id="xlsxConfirmBtn"',
        'id="orphanBox"',
        'id="bindBtn"',
    ):
        assert marker in OWN_SRC, f"个人用页缺少导入元素：{marker}"


def test_import_ui_removed_from_analysis_page():
    """分析页不得再保留导入 UI（职责错位的根因）。"""
    for marker in (
        'id="csvFile"',
        'id="previewBtn"',
        'id="confirmBtn"',
        'id="xlsxPath"',
        'id="xlsxConfirmBtn"',
        'id="bindBtn"',
    ):
        assert marker not in MB_SRC, f"分析页仍残留导入元素：{marker}"


def test_analysis_page_still_consumes_imported_data():
    """分析页仍须消费已导入数据（能力条 + 表现对照状态）。"""
    assert "performance_comparison_available" in MB_SRC, "分析页不再读取表现对照能力"
    assert "analysis_capability_notes" in MB_SRC, "分析页不再展示能力说明"


def test_analysis_page_points_orphan_todo_to_import_page():
    """分析页的待确认归属提醒必须指向能处理它的页面。"""
    assert "/static/own_account.html?dataset_id=" in MB_SRC, "待办跳转未指向个人用页"


# ==================================================================
# 2. 待办栏跳转闭环
# ==================================================================


def test_todo_bar_orphan_jump_carries_dataset_id():
    """待办栏「待处理导入」必须带 dataset_id 落到个人用页。

    否则用户看到待办提醒，跳过去却不知道自己该处理哪一条。
    """
    assert "/static/own_account.html?dataset_id=" in TODO_SRC, "待办跳转未带 dataset_id"
    assert "datasetId" in TODO_SRC, "待办统计未返回待处理数据集"


def test_own_account_preselects_dataset_from_query():
    """个人用页须支持 ?dataset_id= 直接选中目标数据集。"""
    assert 'get("dataset_id")' in OWN_SRC, "个人用页未读取 dataset_id 参数"


# ==================================================================
# 3. CSV 真实导出声明开关
# ==================================================================


def test_csv_real_export_switch_defaults_to_synthetic():
    """CSV 默认必须是 synthetic（防误用护栏），不得默认按真实导出处理。

    ⚠️ 勾选后的取值必须是 `creator_export_unverified`（**不是** `creator_export`）：
    CSV 的真实导出文件**字段映射尚未对真实样本验证过**，
    后端据此在指标 notes / known_limits 里保留「格式兼容性未验证」的说明。
    （曾误传 `creator_export` → 后端白名单拒绝 → 勾选后必然 HTTP 400。）
    """
    assert 'id="csvRealExport"' in OWN_SRC, "缺少真实导出声明开关"
    assert (
        '$("csvRealExport").checked ? "creator_export_unverified" : "synthetic"'
    ) in OWN_SRC, (
        "CSV 来源声明逻辑不符：默认须为 synthetic，真实来源须用 creator_export_unverified"
    )


def test_csv_real_export_switch_requires_explicit_check():
    """开关默认不勾选（checked 不出现即未勾选）。"""
    assert 'id="csvRealExport" checked' not in OWN_SRC, "真实导出开关不得默认勾选"


def test_csv_real_export_has_warning_text():
    """必须提示只有原始后台导出文件才能声明为真实导出。"""
    assert "原始后台导出文件" in OWN_SRC, "缺少防误用提示"
    assert "模拟数据不得当作真实经营证据" in OWN_SRC, "缺少防误用提示"


def test_xlsx_source_switch_defaults_to_synthetic():
    """XLSX 默认也必须是 synthetic —— 与 CSV 保持同一护栏方向。

    ⚠️ 之前 XLSX「不勾选＝真实导出」，与 CSV 相反，容易误用；
    现在统一为「不勾选＝模拟数据，勾选＝真实后台导出」。
    """
    assert 'id="xlsxRealExport"' in OWN_SRC, "缺少 XLSX 真实导出声明开关"
    assert (
        '$("xlsxRealExport").checked ? "creator_export" : "synthetic"'
    ) in OWN_SRC, "XLSX 来源声明逻辑不符：默认须为 synthetic"
    # 旧的「声明为模拟数据」开关（语义相反）不得残留
    assert 'id="xlsxSynthetic"' not in OWN_SRC, "XLSX 来源开关语义未反转（旧开关仍残留）"


def test_frontend_declared_origin_values_are_subset_of_backend_whitelist():
    """前端实际可能发出的 declared_origin 必须 ⊆ 后端路由白名单。

    ⚠️ 这条曾经失败：前端传 `creator_export`，后端白名单只有
    `synthetic | creator_export_unverified` ⇒ 勾选后必然 400，
    但因为旧测试只断言前端字符串、没比对白名单，所以没被发现。
    """
    import re

    from app.api.routes_own_account import router

    # 路由里的白名单字面量
    src = (ROOT / "app" / "api" / "routes_own_account.py").read_text(encoding="utf-8")
    whitelists = re.findall(
        r'declared_origin not in \(([^)]*)\)', src
    )
    assert whitelists, "路由未声明 declared_origin 白名单"
    allowed = set()
    for wl in whitelists:
        allowed |= set(re.findall(r'"([^"]+)"', wl))
    assert allowed >= {"synthetic", "creator_export_unverified", "creator_export"}, (
        f"路由白名单缺少模型层已定义的来源值：{allowed}"
    )

    # 前端实际发送的取值
    sent = set(re.findall(r'declared_origin", \$?\("?\w+"?\)\.checked \? "([^"]+)" : "([^"]+)"', OWN_SRC))
    flat = {v for pair in sent for v in pair}
    assert flat, "未能从前端解析出 declared_origin 取值"
    assert flat <= allowed, (
        f"前端可能发送的来源值 {flat - allowed} 不在后端白名单 {allowed} 内 ⇒ 必然 400"
    )


@pytest.mark.parametrize(
    "origin",
    ["synthetic", "creator_export_unverified", "creator_export"],
)
def test_csv_route_accepts_all_model_declared_origins(origin):
    """**真实 HTTP 路由**验证：模型层合法的三个来源值都必须被 CSV 路由接受。

    ⚠️ 必须走 HTTP 路由，不能只测 service 层 —— 曾经的缺陷正是
    service 层通过、路由层拒绝，而测试只覆盖了 service 层。
    """
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    r = client.post(
        "/api/own-account/imports/preview",
        data={"dataset_id": "ds_not_exist_for_test", "declared_origin": origin},
        files={"file": ("x.csv", b"note_id\nabc\n", "text/csv")},
    )
    # 通过白名单后应因数据集不存在而 404，而不是因来源非法而 400
    assert r.status_code == 404, (
        f"declared_origin={origin} 被 CSV 路由拒绝（HTTP {r.status_code}）：{r.text}"
    )


def test_csv_route_rejects_illegal_origin():
    """非法来源值必须 4xx，不得静默当作真实数据。"""
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    r = client.post(
        "/api/own-account/imports/preview",
        data={"dataset_id": "ds_not_exist_for_test", "declared_origin": "totally_bogus"},
        files={"file": ("x.csv", b"note_id\nabc\n", "text/csv")},
    )
    assert r.status_code == 400, f"非法来源值未被拒绝（HTTP {r.status_code}）"


def test_xlsx_route_rejects_illegal_origin():
    """XLSX 路由同样必须拒绝非法来源值。

    ⚠️ 此前 XLSX 路由**没有白名单**，任何值都会被接受，
    而下游 own_account_xlsx_import.py 把非 synthetic 的值一律当 creator_backend
    ⇒ 非法值会被静默当成真实后台数据。
    """
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    r = client.post(
        "/api/own-account/imports/xlsx/preview",
        data={
            "dataset_id": "ds_not_exist_for_test",
            "declared_origin": "totally_bogus",
            "path": "nonexistent.xlsx",
        },
    )
    # 白名单校验必须发生在文件存在性检查之前 ⇒ 400 而非 404
    assert r.status_code == 400, (
        f"XLSX 非法来源值未在路由层被拒绝（HTTP {r.status_code}）：{r.text}"
    )


def test_xlsx_route_default_origin_is_synthetic():
    """XLSX 路由的默认来源必须是 synthetic（与 CSV 一致）。

    ⚠️ 走真实 HTTP：不传 declared_origin ⇒ 后端用默认值 ⇒ 应被当作 synthetic。
    （用文件不存在来短路：只要不是 400 非法来源，就说明默认值通过了白名单。）
    """
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    r = client.post(
        "/api/own-account/imports/xlsx/preview",
        data={"dataset_id": "ds_not_exist_for_test", "path": "nonexistent.xlsx"},
    )
    # 默认值必须通过白名单 → 不是「非法来源」的 400（后续因文件/数据集缺失而失败）
    assert r.status_code != 400 or "declared_origin" not in r.text, (
        f"XLSX 默认来源被路由拒绝（HTTP {r.status_code}）：{r.text}"
    )


# ==================================================================
# 4. stat_window 日期区间兼容
# ==================================================================


from app.services.module_b_metric_comparability import _observation_days  # noqa: E402


class _M:
    def __init__(self, w):
        self.stat_window = w


@pytest.mark.parametrize(
    "window,expected",
    [
        ("7天", 7.0),
        ("30 天", 30.0),
        ("2026-11-01~2026-12-01", 31.0),
        ("2026-01-01 - 2026-01-07", 7.0),
        ("2026/01/01~2026/01/07", 7.0),
        ("2026年1月1日至2026年1月7日", 7.0),
    ],
)
def test_observation_days_supports_date_range(window, expected):
    """观察时长须能从日期区间推断（含首尾口径）。"""
    assert _observation_days(_M(window)) == expected


@pytest.mark.parametrize("window", ["", "abc", "2026-01-01"])
def test_observation_days_unknown_stays_none(window):
    """无法确定观察时长时必须返回 None（不推测）。"""
    assert _observation_days(_M(window)) is None
