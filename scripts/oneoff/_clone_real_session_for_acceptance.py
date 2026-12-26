"""克隆一份**真实**会话（task34）供真人验收 —— 隔离操作，不污染原会话。

为什么需要：
- 走查会话 `0901`（task41）的 note_id 全是假 ID ⇒「来源」外链必然 404，
  材料正文也只能靠 run_result 回退（无评论）⇒ **无法做真实验收**。
- 本脚本克隆 task34（真实 note_id / 20 个真 Bundle / 6 条真发现 / 2 条真反例），
  产出新的会话：数据完全相同，但 id 不同 ⇒ 用户操作不污染原会话。

⚠️ 只克隆**数据**，不造任何夹具内容。
⚠️ 保持 result_version 与 input_fingerprint 不变 ⇒ 发现选择仍可正常提交。

运行：python -X utf8 scripts/_clone_real_session_for_acceptance.py
输出：打印 session_id。
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.research import session_store

SOURCE = "465fc9c6da654e4bad800c7a44bb3394"  # task34：真实材料 + 真实发现


def main() -> None:
    src = session_store.load_session(SOURCE)
    if src is None:
        raise SystemExit(f"源会话不存在: {SOURCE}")

    rec = copy.deepcopy(src)
    sess = session_store.create_session(user_goal_raw=rec.get("user_goal_raw") or "验收会话")
    sid = sess["research_session_id"]

    # ⚠️ 只带**数据**字段；不复制 stage / active_run_id 等流程状态，
    #    让新会话从「材料已就绪」开始，由验收者自己走完流程。
    rec["research_session_id"] = sid
    rec["stage"] = "materials_ready"
    rec.pop("active_run_id", None)
    session_store.save_session(rec)
    print(sid)


if __name__ == "__main__":
    main()
