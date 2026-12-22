"""OpenCLI DeepFetch 限时与识别常量（可按线上日志再调）。"""

from __future__ import annotations

# 单次命令外层等待（asyncio.wait_for）；与 OpenCLI 进程内自报超时区分记录
OPENCLI_NOTE_TIMEOUT_SEC = 45.0
OPENCLI_COMMENT_TIMEOUT_SEC = 40.0

# 整个 OpenCLI DeepFetch 阶段墙钟预算（含 sleep）
#
# 阶段五 A5：180.0 → 600.0
# 依据（真实 OpenCLI 深读实测，stage_b1_sleep_compare_latest.json / group_a，
# sleep_sec=2.0、n=12）：
#   mean_total_ms = 12790.3  →  12.79s/篇
#   p90_total_ms  = 13482.8
#   batch_wall_sec_monotonic = 153.48（12 篇用掉 153.5s，已占 180s 的 85%）
# 外推 40 篇 ≈ 40 × 12.79s = 512s → 180s 会在第 ~14 篇截断，丢弃 26 篇候选。
# 600 是历史上实际使用过的预算值，留 ~17% 余量。
#
# 注意：这是**允许的最大墙钟**，不是必须耗满 —— 实际采完即正常结束。
# 若真的触顶，wall_budget_hit=True 且未采集篇数会被记入 candidate_funnel
# （见 local_site_crawler_service 的 _candidate_funnel）。
OPENCLI_DEEP_FETCH_WALL_SEC = 600.0

# 命令间隔（计入墙钟预算）
OPENCLI_INTER_CALL_SLEEP_SEC = 2.0

# 剩余预算不足时不再启动新调用
OPENCLI_MIN_REMAINING_FOR_NOTE_SEC = 5.0
OPENCLI_MIN_REMAINING_FOR_COMMENT_SEC = 5.0

# 会话/连接失效关键词（大小写不敏感子串匹配）
OPENCLI_SESSION_ERROR_MARKERS = (
    "detached while handling command",
    "detached",
    "browser bridge",
    "extension not connected",
    "session closed",
    "target closed",
    "browser has been closed",
    "connection closed",
)

# 阶段六 A6-10：平台风控 / 限流 / 签名失效关键词。
#
# 背景（真实运行 c28b439e… 实测）：
#   - "Xiaohongshu security block: … blocked by risk control." → 平台风控
#   - "xiaohongshu comments now requires a full signed URL"      → xsec_token 过期
#
# 这两类错误**不是单篇数据问题**，而是「当前 session / 当前签名整体不可用」：
# 一次触发后，同一 session 后续请求会连坐失败。
# 若不识别，standard 档 6 篇 × 40s 超时 = 白等 240s。
# 故按「会话级失败」处理：命中即停止剩余采集。
#
# 注意：token 过期属**签名时效**问题，同一次运行内 URL 仍有效；
# 跨运行复用旧 Bundle 的 URL 才会命中此处 —— 这是设计约束，不是崩溃。
OPENCLI_RISK_CONTROL_ERROR_MARKERS = (
    "security block",
    "risk control",
    "risk_control",
    "blocked by risk",
    "风控",
    "requires a full signed url",
    "signed url",
    "xsec_token",
    "captcha",
    "验证码",
    "too many requests",
    "rate limit",
    "访问频繁",
)
