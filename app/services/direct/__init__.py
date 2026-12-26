"""Direct（开始创作）任务域：任务存储、生命周期编排、材料解析、写作与评审。

## 边界（按真实依赖确定，不按文件名前缀）

本包只承载**共同构成 Direct 创作任务闭环**的模块：

    task_store          任务记录持久化（最底层，被其余四个依赖）
    task_service        任务生命周期编排（创建 / 同步 run / 状态与结果）
    insights_service    任务绑定材料的解析
    writer_service      写作请求构造
    critic_service      内容评审

⚠️ **不属于本包**（虽然名字带 `direct_` 前缀）：

- `app/services/direct_expression_strategy.py`：被 `shared_creation_core`、
  `agent_service` 等**通用创作模块**使用。
- `app/services/direct_strategy_context.py`：被通用 `critic_service` 使用。

它们的 `direct_` 前缀描述**来源**，不描述**当前归属**。把它们放进来会让
通用模块反向依赖业务包，依赖方向错误。

⇒ **前缀 ≠ 域。** 新文件是否属于本包，看它是否服务于 Direct 创作任务闭环。
"""
