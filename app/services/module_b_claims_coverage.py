"""跨作品层 claims 结构覆盖的**可观测性**判定（甲阶段，纯观测）。

## 这个模块做什么 / 不做什么

**做**：把「跨作品层是否产生了 claims、结构覆盖检查是否执行、结果如何」
表达成一个**可追踪的状态字符串**，写进 `step_status["claims_coverage"]`。

**不做**：
- ❌ 不改变模型行为（不改 Prompt、不调 LLM）
- ❌ 不改变 `compute_run_status` 的整体状态推导（分析完成 ≠ 结构覆盖完整，
  两者是**正交**的两件事，不能混为一谈）
- ❌ 不丢弃任何观察
- ❌ 不新增任何规则评分层
- ❌ **不做任何语义蕴含判断** —— 本模块只看**结构**

## 状态取值

| 状态 | 含义 |
|---|---|
| `passed` | **所有**观察都有 claims，且结构覆盖检查全部通过 |
| `missing` | **至少一条**观察没有 claims（**部分缺失同样算 missing**） |
| `failed` | claims 存在，但出现悬空引用等结构问题（**优先于 missing**） |
| `not_applicable` | 没有产生需要检查的跨作品观察 |
| `not_attempted` | 旧记录、未执行相关步骤，或当时尚未启用 claims 契约 |

## 关于历史数据的关键约束

**契约（`module_b_crosswork_contract.py`）于 2026-11-22 10:43 落地**，
在此之前生成的记录**本来就不该有 claims**。
把那些记录标记成 `missing` 会**污染历史数据** —— 它们不是失败，是"当时还没有这个能力"。

因此 `not_attempted` 的判定依据是**记录自身携带的时间戳与契约落地时间的比较**，
而不是"claims 为空"本身。

> ⚠️ 时间基准必须与契约文件的实际落地时间一致。
> 该常量由 `CLAIMS_CONTRACT_INTRODUCED_AT` 显式声明，
> **不得**用运行时"今天"来推断 —— 否则历史记录会随时间漂移。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: claims 契约（`app/models/module_b_crosswork_contract.py`）的落地时间。
#:
#: 取值依据：该文件 mtime = 2026-11-22 10:43:16（与
#: `app/prompts/module_b_cross_work_prompt.txt` 同一批次）。
#:
#: **早于此刻生成的记录没有 claims 属于正常**，标记为 `not_attempted`，
#: **不得**追溯标记为 `missing` / `failed`。
CLAIMS_CONTRACT_INTRODUCED_AT = "2026-11-22T10:43:00"

#: 全部合法状态取值。
CLAIMS_COVERAGE_STATES = (
    "passed",
    "missing",
    "failed",
    "not_applicable",
    "not_attempted",
)

#: 契约落地之前的历史记录 —— 视为"当时尚未启用 claims 契约"。
_PRE_CONTRACT = "not_attempted"


def _parse_ts(value: Any) -> Optional[str]:
    """把记录里的时间戳规整成可比较的字符串；无法识别时返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    # 统一分隔符（'T' 或空格）后取前 19 位，够比较到秒。
    return text.replace(" ", "T")[:19]


def is_pre_contract_record(created_at: Any) -> bool:
    """该记录是否生成于 claims 契约落地之前。

    时间戳缺失或无法解析时**保守判为 pre-contract**（`not_attempted`）——
    宁可漏标也不误标，避免污染历史数据。
    """
    ts = _parse_ts(created_at)
    if ts is None:
        return True
    return ts < CLAIMS_CONTRACT_INTRODUCED_AT


def _observation_claims(obs: Any) -> List[Any]:
    """从观察里取出 claims 列表；兼容 dict 与对象两种形态。"""
    if obs is None:
        return []
    claims = getattr(obs, "claims", None)
    if claims is None and isinstance(obs, dict):
        claims = obs.get("claims")
    return list(claims or [])


def _observation_notes(obs: Any) -> List[str]:
    """从观察里取出 claims_coverage_notes；兼容 dict 与对象两种形态。"""
    notes = getattr(obs, "claims_coverage_notes", None)
    if notes is None and isinstance(obs, dict):
        notes = obs.get("claims_coverage_notes")
    return [str(n) for n in (notes or [])]


def _observation_coverage_passed(obs: Any) -> Optional[bool]:
    """从观察里取出 claims_coverage_passed；None 表示"没有该信息"。"""
    flag = getattr(obs, "claims_coverage_passed", None)
    if flag is None and isinstance(obs, dict):
        flag = obs.get("claims_coverage_passed")
    if flag is None:
        return None
    return bool(flag)


def classify_claims_coverage(
    observations: Sequence[Any],
    *,
    created_at: Any = None,
    step_attempted: bool = True,
) -> str:
    """判定跨作品层 claims 覆盖状态。

    ## 判定顺序（顺序本身承载语义，不可调换）

    1. **未执行** → `not_attempted`
       - 该步骤本身没跑（`step_attempted=False`）
       - 或记录生成于 claims 契约落地之前 → 历史记录，**不追溯标记**
    2. **无观察** → `not_applicable`
       - 没有产生任何跨作品观察，没有需要检查的对象
    3. **存在 claims 结构校验失败** → `failed`
       - 有悬空引用 / 无证据引用 / 未验证证据引用等结构问题
    4. **存在至少一条观察没有 claims** → `missing`
       - **部分缺失同样算 missing** —— 结构覆盖不完整就不能声称通过
       - 结构覆盖检查被绕过（`verify_claim_coverage` 在空 claims 下无从执行）
    5. **其余** → `passed`
       - 所有观察均有 claims，且结构检查全部通过

    ### 为什么 `failed` 优先于 `missing`

    当「部分观察缺 claims」与「部分观察有结构错误」同时存在时，
    记 `failed` —— 因为结构错误是**已确认的缺陷**，缺失只是**未产出**，
    前者的诊断信息更具体、更需要被优先暴露。

    但**两类问题的数量都必须在 `coverage_summary` 中分别保留**，
    不能因为最终状态优先返回 `failed` 就丢掉缺失信息。

    ## 参数

    - `observations`：跨作品观察列表（`CrossWorkObservation` 或等价的 dict）。
    - `created_at`：记录生成时间戳，用于历史数据豁免。
    - `step_attempted`：跨作品步骤是否被执行过。
    """
    if not step_attempted:
        return _PRE_CONTRACT if is_pre_contract_record(created_at) else "not_attempted"
    if is_pre_contract_record(created_at):
        return _PRE_CONTRACT

    obs_list = list(observations or [])
    if not obs_list:
        return "not_applicable"

    total = len(obs_list)
    with_claims = sum(1 for obs in obs_list if _observation_claims(obs))
    missing = total - with_claims

    # 3. 存在结构校验失败 → failed（优先于 missing）
    #    注意：claims_coverage_passed=False 但 notes 为空也是失败
    #    （说明检查判定未通过却没留下原因 —— 属于可观测性缺陷，同样要暴露）。
    failed = False
    for obs in obs_list:
        notes = _observation_notes(obs)
        passed = _observation_coverage_passed(obs)
        if notes:
            failed = True
            break
        if passed is False:
            failed = True
            break
    if failed:
        return "failed"

    # 4. 存在至少一条观察没有 claims → missing
    #    **部分缺失同样算 missing**：结构覆盖不完整就不能声称通过。
    if missing > 0:
        return "missing"

    # 5. 所有观察均有 claims 且结构检查全部通过
    return "passed"


def coverage_summary(
    observations: Sequence[Any],
) -> Dict[str, int]:
    """给出 claims 覆盖的**分子/分母**统计（纯观测，不参与判定）。

    保留实际分子分母，避免"只有很少的跨作品观察时只看百分比就宣布稳定达标"。

    ## 字段说明

    - `observations_total`：跨作品观察总数
    - `observations_with_claims`：产出了 claims 的观察数
    - `observations_missing_claims`：**未产出 claims 的观察数**
      （= `observations_total - observations_with_claims`）
    - `observations_failed`：结构覆盖校验**失败**的观察数
    - `claims_total`：全部观察的子主张总数

    **缺失数量与结构失败数量分别统计、分别保留** ——
    当最终状态优先返回 `failed` 时，缺失信息仍必须可见，不得丢失。
    """
    obs_list = list(observations or [])
    total = len(obs_list)
    with_claims = sum(1 for obs in obs_list if _observation_claims(obs))
    total_claims = sum(len(_observation_claims(obs)) for obs in obs_list)
    failed = sum(
        1
        for obs in obs_list
        if _observation_notes(obs) or _observation_coverage_passed(obs) is False
    )
    return {
        "observations_total": total,
        "observations_with_claims": with_claims,
        "observations_missing_claims": total - with_claims,
        "observations_failed": failed,
        "claims_total": total_claims,
    }


def coverage_note_line(
    state: str,
    summary: Dict[str, int],
) -> str:
    """生成一行可读说明，写进 `known_limits`（可追踪，不参与状态推导）。

    `missing` 必须区分「全部缺失」与「部分缺失」——
    部分缺失时**不得**使用「均未产出」这类不准确表述。
    `failed` 在缺失与结构失败并存时，必须**同时**说明两类问题。
    """
    total = summary.get("observations_total", 0)
    with_claims = summary.get("observations_with_claims", 0)
    claims_total = summary.get("claims_total", 0)
    failed = summary.get("observations_failed", 0)
    missing = summary.get("observations_missing_claims", total - with_claims)

    if state == "not_attempted":
        return "claims 契约落地前生成的记录，未执行结构覆盖检查。"
    if state == "not_applicable":
        return "未产生跨作品观察，无结构覆盖检查对象。"

    if state == "missing":
        if missing >= total:
            # 全部缺失
            return (
                f"已产生 {total} 条跨作品观察，但均未产出 claims，"
                "结构覆盖检查被绕过（claims_coverage=missing）。"
            )
        # 部分缺失 —— 不能说「均未产出」
        return (
            f"已产生 {total} 条跨作品观察，其中 {missing} 条未产出 claims"
            f"（{with_claims}/{total} 条含 claims，共 {claims_total} 条子主张），"
            "结构覆盖不完整（claims_coverage=missing）。"
        )

    if state == "failed":
        base = (
            f"跨作品观察 {total} 条，其中 {with_claims} 条含 claims"
            f"（共 {claims_total} 条子主张），{failed} 条存在结构覆盖问题。"
        )
        if missing > 0:
            # 缺失与结构失败并存 —— 两类问题都要说明
            base += f" 另有 {missing} 条未产出 claims。"
        return base

    return (
        f"跨作品观察 {total} 条，{with_claims} 条含 claims"
        f"（共 {claims_total} 条子主张），结构覆盖检查全部通过。"
    )
