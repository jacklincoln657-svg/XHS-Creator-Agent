"""洞察管道的阶段检查点**元数据**（指纹 + 阶段状态）。

## 定位

只回答两个问题：

1. 磁盘上已有的某一层产物，**是否对应当前任务与当前输入**？
2. 本次管道执行到哪一步、哪一步失败？

## 为什么不把指纹写进各层产物

`a_layer.json` / `b_layer.json` / `c_layer.json` / `report_layer.json` 是**结果**，
由各自的 store 原子写入并回读校验。再对它们做一次读改写去塞指纹，只会增加
「写坏已保存结果」的风险。指纹是**关于产物的元数据**，因此单独放在
`data/raw/research_runs/{run_id}/checkpoints.json`（原子写）。

⚠️ 这不是第二套状态系统：
- 它**不复制任何分析结果**，只有指纹字符串与时间戳。
- 它缺失或损坏时，一律视为「无效」⇒ 重跑该层（安全的失败方向）。

## 不做的事

- ⛔ 不判断「报告内容好不好」，只判断「产物是否对应当前输入」。
- ⛔ 不负责自动重试（那是编排层的事）。
- ⛔ 不支持「长期研究项目 / 反复更新报告」（一个会话一个题材）。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
logger = logging.getLogger(__name__)

#: 固定展示/执行顺序（前端五个阶段的后端对应名）。
STAGES: tuple = ("materials", "a_layer", "b_layer", "c_layer", "report_layer")

#: 各层产物文件名（失效时删除）。`materials` 没有自己的产物：
#: 它对应的是采集侧的 `insight_comments.json`，**不由本模块删除**。
ARTIFACTS: Dict[str, str] = {
    "a_layer": "a_layer.json",
    "b_layer": "b_layer.json",
    "c_layer": "c_layer.json",
    "report_layer": "report_layer.json",
}

#: 依赖关系（上游重跑 ⇒ 下游必须失效）。
#: ⚠️ A、B 是**并行兄弟**，互不依赖；两者都汇入 C。
DOWNSTREAM: Dict[str, tuple] = {
    "materials": ("a_layer", "b_layer", "c_layer", "report_layer"),
    "a_layer": ("c_layer", "report_layer"),
    "b_layer": ("c_layer", "report_layer"),
    "c_layer": ("report_layer",),
    "report_layer": (),
}

#: 各层用到的提示词模板（内容变化 ⇒ 指纹变化 ⇒ 重跑）。
STAGE_PROMPTS: Dict[str, tuple] = {
    "a_layer": ("insight_corpus_profile_prompt.txt", "insight_corpus_synthesis_prompt.txt"),
    "b_layer": (
        "insight_user_insight_stage1_prompt.txt",
        "insight_user_insight_stage1_backfill_prompt.txt",
        "insight_user_insight_stage2_prompt.txt",
        "insight_user_insight_stage2_crossgroup_prompt.txt",
        "insight_user_insight_stage3_prompt.txt",
    ),
    "c_layer": ("insight_creator_opportunity_prompt.txt",),
    "report_layer": ("insight_report_prompt.txt",),
}

#: 指纹算法版本；任何会影响结果的输入定义变化时递增，使旧产物自动失效。
FINGERPRINT_VERSION = 1

CHECKPOINT_FILE = "checkpoints.json"


def checkpoint_path(run_id: str) -> Path:
    from app.services.research.run_store import run_dir

    return run_dir(run_id) / CHECKPOINT_FILE


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_checkpoints(run_id: str) -> Dict[str, Any]:
    """读取检查点元数据；缺失/损坏时返回空字典（⇒ 全部视为无效）。"""
    path = checkpoint_path(run_id)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 元数据坏了不能阻断管道
        logger.warning("checkpoints.json 读取失败（视为无检查点）：%s", exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_checkpoints(run_id: str, payload: Dict[str, Any]) -> None:
    from app.services.research.run_store import atomic_write_json

    atomic_write_json(checkpoint_path(run_id), payload)


def _sha_file(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _sha_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _brief_sha(run_id: str) -> str:
    from app.services.research.run_store import request_path

    path = request_path(run_id)
    if not path.is_file():
        return ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return ""
    brief = (payload or {}).get("research_brief") or {}
    return _sha_text(json.dumps(brief, ensure_ascii=False, sort_keys=True))


def _prompt_sha(names: Iterable[str]) -> str:
    # 与 insight_pipeline._PROMPT_DIR 同一取法（app/prompts）。
    root = Path(__file__).resolve().parents[2] / "prompts"

    parts: List[str] = []
    for name in names:
        path = root / name
        try:
            parts.append(name + ":" + _sha_text(path.read_text(encoding="utf-8")))
        except OSError:
            # 提示词缺失 ⇒ 指纹为空 ⇒ 该层不会被复用（安全方向）。
            parts.append(name + ":missing")
    return _sha_text("|".join(parts))


def stage_fingerprint(run_id: str, stage: str) -> str:
    """某一层的输入指纹。

    组成：语料内容 + 研究简报 + 该层提示词模板 + 模型名 + 算法版本。

    ⚠️ 语料或简报一变，A/B/C/报告层全部失效 —— 这是有意的：三层读的是同一份语料。
    ⚠️ 只影响某一层的提示词变化，只让该层失效。
    """
    from app.services.research.run_store import insight_comments_path

    try:
        from app.core.config import settings

        model = str(getattr(settings, "openai_model", "") or "")
    except Exception:  # noqa: BLE001
        model = ""

    parts = [
        f"v{FINGERPRINT_VERSION}",
        f"stage:{stage}",
        f"corpus:{_sha_file(insight_comments_path(run_id))}",
        f"brief:{_brief_sha(run_id)}",
        f"prompts:{_prompt_sha(STAGE_PROMPTS.get(stage, ()))}",
        f"model:{model}",
    ]
    return _sha_text("|".join(parts))


def stage_status(run_id: str, stage: str, fingerprint: str) -> str:
    """``valid`` | ``stale`` | ``missing``。

    - ``missing``：没有检查点记录，或产物文件不存在。
    - ``stale``：产物在，但指纹与当前输入不符（上游/语料/提示词变了）。
    - ``valid``：产物存在且指纹一致，可复用。
    """
    from app.services.research.run_store import run_dir

    name = ARTIFACTS.get(stage)
    if not name or not (run_dir(run_id) / name).is_file():
        return "missing"
    entry = load_checkpoints(run_id).get(stage)
    if not isinstance(entry, dict) or not entry.get("fingerprint"):
        # 历史产物（指纹机制之前生成的）⇒ 无指纹即不可信，按无效处理。
        return "stale"
    return "valid" if entry.get("fingerprint") == fingerprint else "stale"


def mark_stage(run_id: str, stage: str, fingerprint: str, *, state: str = "done",
               extra: Optional[Dict[str, Any]] = None) -> None:
    """记录某层已完成（并记下它的输入指纹）。"""
    payload = load_checkpoints(run_id)
    entry: Dict[str, Any] = {
        "fingerprint": fingerprint,
        "state": state,
        "saved_at": _utc_now(),
    }
    if extra:
        entry.update(extra)
    payload[stage] = entry
    _save_checkpoints(run_id, payload)


def drop_stage(run_id: str, stage: str) -> bool:
    """删除某一层的检查点记录**与产物文件**（重跑前必须做）。

    返回是否真的删掉了产物。
    """
    payload = load_checkpoints(run_id)
    changed = False
    if stage in payload:
        payload.pop(stage, None)
        changed = True
        _save_checkpoints(run_id, payload)

    name = ARTIFACTS.get(stage)
    removed = False
    if name:
        from app.services.research.run_store import run_dir

        path = run_dir(run_id) / name
        try:
            if path.is_file():
                path.unlink()
                removed = True
        except OSError as exc:
            logger.warning("删除旧产物失败 %s：%s", path, exc)
    return removed or changed


def invalidate_from(run_id: str, stage: str) -> List[str]:
    """让某层**及其所有下游**失效（删检查点 + 删产物）。

    ⚠️ 必须显式做，不能只靠指纹：重跑 B 并不会改变报告层的输入指纹，
       旧报告会被误判为「有效」而直接返回。
    """
    targets: List[str] = [stage]
    stack = list(DOWNSTREAM.get(stage, ()))
    while stack:
        cur = stack.pop()
        if cur in targets:
            continue
        targets.append(cur)
        stack.extend(DOWNSTREAM.get(cur, ()))
    for t in targets:
        drop_stage(run_id, t)
    return targets


def mark_failed(run_id: str, stage: str, error: str) -> None:
    """记录某层失败，并**删除它的旧产物**。

    ⚠️ 为什么必须删：失败时若上一轮的 `*_layer.json` 留在原地，下游会
    拿**陈旧输入**继续跑并"成功"（实测：B 失败后 C 用旧 B 结果跑出 13 条机会，
    状态却显示一切正常）。删掉后下游会明确报「缺输入」，而不是假装成功。
    """
    payload = load_checkpoints(run_id)
    payload[stage] = {
        "state": "failed",
        "error": str(error or "")[:300],
        "saved_at": _utc_now(),
    }
    _save_checkpoints(run_id, payload)

    from app.services.research.run_store import run_dir

    name = ARTIFACTS.get(stage)
    if name:
        try:
            path = run_dir(run_id) / name
            if path.is_file():
                path.unlink()
        except OSError as exc:
            logger.warning("删除失败层旧产物失败 %s：%s", path, exc)


def patch_pipeline(run_id: str, **fields: Any) -> None:
    """把管道进度写进 run 记录的 ``pipeline`` 子对象。

    ⚠️ 只动 ``pipeline``，**不改** ``status`` / ``stage``（那是采集任务的语义）。
    ⚠️ 写失败不能影响研究本身：这里吞掉异常并只记日志。
    """
    from app.services.research.run_store import load_run, update_run

    try:
        record = load_run(run_id) or {}
        pipe = dict(record.get("pipeline") or {})

        stages_patch = fields.pop("stages", None)
        if stages_patch:
            stages = dict(pipe.get("stages") or {})
            stages.update(stages_patch)
            pipe["stages"] = stages

        # 各层耗时按 key 合并（否则后写的层会覆盖先写的层）。
        timings_patch = fields.pop("timings", None)
        if timings_patch:
            timings = dict(pipe.get("timings") or {})
            timings.update(timings_patch)
            pipe["timings"] = timings

        pipe.update(fields)
        pipe["updated_at"] = _utc_now()
        update_run(run_id, pipeline=pipe)
    except Exception as exc:  # noqa: BLE001 - 进度记录不能成为新的失败源
        logger.warning("pipeline 状态写入失败：%s", exc)


class stage_span:
    """阶段状态的**唯一**写入入口（上下文管理器）。

    ## 为什么需要它

    此前每个阶段各自手写 ``patch_pipeline(stages={...})``，于是：

    - A/B 开始前写了 ``running``，C 与报告层**漏写** ⇒ 前端显示「等待执行」；
    - 阶段抛异常时直接 ``return`` ⇒ 状态停在 ``running``，前端永远转圈，
      也没有「重试」按钮（按钮只在 ``failed`` 时才画）。

    漏写不会报错，只会静默显示成错的状态。本类把三条路径固定下来：

    | 出口 | 写入 |
    |---|---|
    | 进入 | ``running`` |
    | 正常退出 | ``done`` |
    | 异常退出 | ``failed``（异常照常向上抛） |

    ## 用法

    ``with stage_span(run_id, "c_layer"): ...``（同步，编排层本来就是同步调用
    ``patch_pipeline``）。需要「复用 / 跳过」这类非执行态时，在进入前用
    ``patch_pipeline(stages={...: "reused"})`` 直接写并**不要**进入本上下文。

    ⚠️ 不写 ``stage``（当前阶段名）也不写 ``timings``：那两件事由调用方决定，
    本类只负责单层的状态值。
    """

    def __init__(self, run_id: str, stage: str) -> None:
        self.run_id = run_id
        self.stage = stage
        #: 调用方可显式指定正常退出时的状态（如 ``summary["ok"]`` 为假 ⇒ ``failed``）。
        self.state: Optional[str] = None

    def __enter__(self) -> "stage_span":
        patch_pipeline(self.run_id, stages={self.stage: "running"})
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type:
            state = "failed"
        else:
            state = self.state or "done"
        patch_pipeline(self.run_id, stages={self.stage: state})
        return False  # 不吞异常



def read_pipeline(run_id: str) -> Dict[str, Any]:
    from app.services.research.run_store import load_run

    record = load_run(run_id) or {}
    pipe = record.get("pipeline")
    return pipe if isinstance(pipe, dict) else {}


__all__ = [
    "STAGES",
    "ARTIFACTS",
    "DOWNSTREAM",
    "STAGE_PROMPTS",
    "FINGERPRINT_VERSION",
    "CHECKPOINT_FILE",
    "checkpoint_path",
    "load_checkpoints",
    "stage_fingerprint",
    "stage_status",
    "mark_stage",
    "mark_failed",
    "drop_stage",
    "invalidate_from",
    "patch_pipeline",
    "read_pipeline",
    "stage_span",
]
