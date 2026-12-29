# 社区洞察只读 MCP（Insight MCP）

把已有 FastAPI 洞察只读接口暴露给 Cursor / Claude Desktop 等 MCP 客户端。  
**不**创建会话、**不**采集、**不**启动研究。

入口脚本：`insight_mcp_server.py`（与旧的 `mcp_server.py` 写稿/发布 MCP **分开**）。

## 使用前必读（两进程 + 首次开开关）

Cursor 里要读到洞察报告，需要同时满足：

1. **进程 A**：本机 FastAPI 已启动（`python run.py`，默认 `http://127.0.0.1:8000`）  
2. **进程 B**：Cursor 拉起的 `insight_mcp_server.py`（由 MCP 配置自动启动）  
3. **首次**：在 Cursor **Tools & MCPs** 里找到 `xhs-insight-read` → 点开 → 打开 Source 旁开关 → Done  
   （列表页没有开关；开关在点进去之后的配置对话框里。）

没起 FastAPI 时，可先调 `ping_insight_api`；失败会提示「请先 python run.py」。

## 依赖关系

```text
Cursor / Claude
    │  stdio
    ▼
insight_mcp_server.py          ← MCP Server（本仓库）
    │  HTTP GET
    ▼
python run.py  (FastAPI :8000) ← 必须先启动
    │
    ▼
本地 data/ 中已有洞察会话与 report_layer
```

只读已有结果时：**不需要**小红书登录态、Playwright、OpenCLI、小红书 MCP。

## 工具

| 工具 | 对应 HTTP | 说明 |
|---|---|---|
| `ping_insight_api` | `GET .../insight-history?limit=1` | 健康检查；API 未起时返回明确 hint |
| `list_insight_sessions` | `GET /research-sessions/insight-history` | **默认只列 `has_report=true`**；带短标题 `goal_summary` |
| `get_insight_report` | `GET /research-sessions/{session_id}/research-report` | **默认省略 `evidence_items`**；主键为 `session_id` |
| `get_insight_progress` | `GET /research-sessions/{session_id}/insight-progress` | 管道进度；无 run 时字段可空 |

可选参数：

- `list_insight_sessions(has_report_only=false)` → 含空会话  
- `get_insight_report(omit_evidence_items=false)` → 需要核对证据时再要全量  

## 启动

1. 在项目根目录启动 API：

```bash
python run.py
```

默认：`http://127.0.0.1:8000`。若端口或主机不同，设置环境变量 `XHS_API_BASE`。

2. 手动试跑 MCP（可选，stdio 会被占用）：

```bash
python insight_mcp_server.py
```

## Cursor 连接示例

工作区已写入项目级配置：`agent项目/.cursor/mcp.json`（指向本仓库 venv 与 `insight_mcp_server.py`）。

若需手写全局配置，路径改成你的本机绝对路径：

```json
{
  "mcpServers": {
    "xhs-insight-read": {
      "command": "D:/path/to/xhs_content_agent-main/.venv/Scripts/python.exe",
      "args": ["D:/path/to/xhs_content_agent-main/insight_mcp_server.py"],
      "env": {
        "XHS_API_BASE": "http://127.0.0.1:8000"
      }
    }
  }
}
```

建议使用项目虚拟环境里的 Python，以便找到已安装的 `mcp` / `httpx`。  
本仓库按 **mcp 2.x**（`MCPServer`）编写；若本机仍是 mcp 1.x，需升级到 2.x 或自行改回 `FastMCP`。

配置被 Cursor 识别后，在 **Tools & MCPs** 里会出现 `xhs-insight-read`。  
**首次需手动把该条目从 Disabled 打开**（点条目 → 打开 Source 旁开关 → Done）。启用后应看到：`ping_insight_api`、`list_insight_sessions`、`get_insight_report`、`get_insight_progress`。

## 建议调用顺序

1. （可选）`ping_insight_api` → 确认 FastAPI 已起  
2. `list_insight_sessions` → 用 `goal_summary` / `research_session_id` 选会话  
3. `get_insight_report(session_id=...)` → 默认瘦身视图；要证据再 `omit_evidence_items=false`  
4. 若任务可能仍在跑 → `get_insight_progress(session_id=...)`

## 与旧 `mcp_server.py` 的区别

| | `mcp_server.py` | `insight_mcp_server.py` |
|---|---|---|
| 能力 | 旧流水线写稿 / 配图 / 发布 | 洞察只读 |
| 依赖 | 业务服务进程内调用；发布需小红书 MCP | 仅 HTTP 调本机 FastAPI |
