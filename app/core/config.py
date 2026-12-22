from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional


class Settings(BaseSettings):
    app_name: str = "XHS Content Agent"
    app_version: str = "0.1.0"
    debug: bool = True
    host: str = "127.0.0.1"
    port: int = 8000

    # 文案 / 选题 LLM（可走 DeepSeek 等 OpenAI 兼容接口）
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_temperature: float = 0.7
    openai_base_url: Optional[str] = None
    # 洞察评论清洗的并发批数（中转站限流时调小）
    insight_cleanup_concurrency: int = 4
    # 洞察入口方向过滤的并发篇数（1 = 串行）。
    # ⚠️ 2026-12-21：方向过滤此前在事件循环里**同步串行**调用 LLM，
    #    几百篇时把整个 uvicorn 事件循环占住（服务无响应、CPU≈0%、
    #    status.json 停止更新）。现在改为 to_thread + 信号量限流。
    #    只并行「调用模型」，结果按原顺序汇总 ⇒ 过滤产出与并发度无关。
    insight_entry_filter_concurrency: int = 4

    # 文生图：独立凭证（推荐 siliconflow；也可 openai）
    image_provider: str = "siliconflow"  # siliconflow | openai
    image_api_key: str = ""
    image_base_url: Optional[str] = "https://api.siliconflow.cn/v1"
    # 便宜快速示例；可在控制台换成其它 FLUX / Qwen-Image 等
    image_model: str = "black-forest-labs/FLUX.1-schnell"
    image_size: str = "1024x1024"
    image_output_dir: str = "data/output/images"

    # 飞书多维表格
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_app_token: str = ""
    feishu_table_id: str = ""           # 爬虫数据表
    feishu_publish_table_id: str = ""   # AI 生成笔记表

    # 小红书 MCP 服务地址
    xhs_mcp_url: str = "http://localhost:18060"
    # MCP 协议端点（Streamable HTTP）
    xhs_mcp_endpoint: str = "http://localhost:18060/mcp"
    # MCP 二进制路径（用于后端自动启动）
    xhs_mcp_binary: str = ""

    # ── 本机外部可执行文件（可选；留空则自动查找）──────────────────
    # ⚠️ 目的：让项目脱离某台开发机的目录布局。
    #    - 留空（默认）⇒ 沿用原来的自动查找（which / APPDATA / ProgramFiles）。
    #    - 填了 ⇒ **只用填的那个路径**；路径无效时明确报错，不静默切换。
    #      静默回退会让人以为配置生效了，实际跑的是另一份二进制。
    node_binary: Optional[str] = None      # Node.js 可执行文件
    opencli_main_js: Optional[str] = None  # OpenCLI 入口 main.js
    chrome_binary: Optional[str] = None    # Chrome 可执行文件

    # ── 外部事实研究 ────────────────────────────────────────────
    # ⚠️ **2026-12-02（E2 修 1）**：Tavily Key 的**唯一权威来源**是
    #    `app.services.external_web_client.tavily_api_key()`
    #    （进程环境 → 项目 .env → **父目录** agent项目/.env）。
    #    ⚠️ 此前 `settings.tavily_api_key` 只读 `model_config.env_file`（项目 `.env`）
    #    ⇒ 父目录有 key 时它恒为空 ⇒ **两套 key 源分裂**（且此字段零引用者）。
    #    ⇒ 现在它**委托**给权威来源，不再自己解析。
    #
    # ⚠️ **不要在这里 import external_web_client 的模块级代码**（避免循环依赖）——
    #    该模块只依赖 `app.models.external_facts`，不依赖 `app.core.config` ⇒ 安全。
    tavily_api_key: str = ""
    # 外部事实研究总开关。
    # ⚠️ **2026-12-02（E2 修 2）**：此前这是**死开关**（定义后零引用者）
    #    ⇒ 运维以为设了就能关，实际外部研究一直在跑。
    #    ⇒ 现在**真正接线**（见 `external_research_session.assess_and_run_for_session`）。
    # ⚠️ 默认 **True** —— 保持「接线前」的实际行为（外部研究一直在跑）。
    #    ⇒ 运维显式设 `EXTERNAL_RESEARCH_ENABLED=false` 才会真的关闭。
    external_research_enabled: bool = True
    # ── 模块 C：洞察（社区探索）─────────────���──────────────────────────
    # 洞察评论采集预算（配置默认；本轮 run 可覆盖；不是创作 budget_tier）
    insight_first_collect: int = 50
    insight_per_note_cap: int = 150
    insight_global_cap: int = 1000
    # ── 新 A 层（全语料两阶段：A1 按篇画像 → A2 跨篇综合）──────────────
    # A2 单次调用的输出 token 上限。
    # ⚠️ 这是**实验得出的配置值**，不是通用结论：8000/16000/32000 均实测失败
    #    （截断或推理吃满额度），64000 才完整结束。
    # ⚠️ 部署前必须确认模型与中转站确实支持该上限；不支持时会被服务端拒绝，
    #    此时应下调并接受 A2 可能失败（代码会检查 finish_reason，不会把
    #    截断结果当成功）。
    insight_a2_max_output_tokens: int = 64000
    # A1 按篇分析的并发度（1 = 串行）。产出内容不随并发度变化。
    insight_a_concurrency: int = 4
    # B 层 Stage 1 / Stage 2 局部批次的并发度（1 = 串行）。
    # ⚠️ 只并行「调用模型」，结果仍按作业原顺序组装 ⇒ 产出与并发度无关。
    insight_b_concurrency: int = 4
    # B 层单次模型调用的输出 token 上限。
    # ⚠️ 真实故障驱动（2026-12-21）：不设上限时吃中转站默认值，Stage 2 某一组
    #    输出被截断（finish_reason='length'，14792 字符半截 JSON），两次尝试都失败，
    #    整层 B 失败。A2 在同一问题上已实测需要 64000。
    #    截断会被代码判为失败，不会当作成功。
    insight_b_max_output_tokens: int = 64000
    # 洞察路径单次模型调用的超时（秒）与 SDK 重试上限。
    # ⚠️ SDK 默认 read=600s、重试 2 次 ⇒ 一条无响应请求最坏可挂约 30 分钟，
    #    期间 B 层既无进度也无输出。洞察路径显式收紧；创作路径不传、行为不变。
    insight_llm_timeout_sec: float = 180.0
    insight_llm_max_retries: int = 1
    # C 层（创作机会分析）单次调用的输出 token 上限。
    # ⚠️ C 一次调用产出全部机会，输出比 A2 单路短得多；32000 尚未实测到截断，
    #    真实语料实测后按需调整。截断会被代码判为失败，不会当作成功。
    insight_c_max_output_tokens: int = 32000
    # 整理层（ABC → 研究报告）单次调用的输出 token 上限。
    # ⚠️ 整理层一次调用产出整份报告，输出长度随主题数量增长；截断会被代码判为失败，
    #    不会当作成功。真实语料实测后按需调整。
    insight_report_max_output_tokens: int = 32000
    # 单次外部研究的全局截止时间（秒）
    external_research_timeout_sec: float = 120.0
    # 工具调用上限
    external_research_web_search_limit: int = 8
    external_research_web_fetch_limit: int = 6
    external_research_model_call_limit: int = 12
    # 说明：证据口径**只有一套**（内容创作定位）——
    #   supported 需要「至少一条带可读摘录、且已落地到 Collector 的来源」，
    #   搜索摘要与抓取正文同等可用；
    #   能否作为确定事实写入正文，由材料块三态分级决定。
    # 历史上的 strict/relaxed 双模式已合并，不保留开关。

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()


# ⚠️ **2026-12-02（E2 修 1）**：让 `settings.tavily_api_key` 反映**权威来源**的值。
#
# ⚠️ **为什么不放在 Settings 里做**：Pydantic 的字段默认值在类定义时求值，
#    而权威来源（`external_web_client`）需要读**父目录 .env** ⇒ 放这里最简单。
#
# ⚠️ **为什么不删掉这个字段**：它是**对外可见的配置状态**（`/health`、运维排查都用它）
#    ⇒ 保留但改成"委托"，消除「两套 key 源」。
def _sync_tavily_key() -> None:
    try:
        from app.services.external_web_client import tavily_api_key as _auth_key
    except Exception:  # noqa: BLE001 —— 拿不到就保持空，不影响其它功能
        return
    try:
        value = (_auth_key() or "").strip()
    except Exception:  # noqa: BLE001 —— 权威源异常 ⇒ 保持原值，不让 app 启动失败
        return
    # ⚠️ **权威源为空 ⇒ 一并清空**（不保留旧值）
    #    否则「key 已被移除」时 `settings` 仍显示旧 key ⇒ 又是**假状态**。
    settings.tavily_api_key = value


_sync_tavily_key()