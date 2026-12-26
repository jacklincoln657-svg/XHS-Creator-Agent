# 洞察研究报告 · 静态示例

主题：**独居青年在出租屋生活中的真实困扰**

这是一份从真实洞察研究会话导出的**只读快照**，用于给 GitHub 访客看产品效果。

## 怎么看

| 方式 | 说明 |
|---|---|
| 直接打开 | 下载 / clone 后用浏览器打开 [`index.html`](./index.html) |
| GitHub Pages | 若仓库已开 Pages，访问 `…/docs/examples/insight-report/` |
| 临时预览 | 用 [htmlpreview.github.io](https://htmlpreview.github.io/) 打开 raw `index.html` 链接 |

不需要启动本地后端。

## 文件

| 文件 | 用途 |
|---|---|
| `index.html` | 可离线阅读的完整报告页 |
| `sample-report.json` | 同源视图数据（`GET …/research-report` 的快照） |

## 重新导出

本地服务跑着、且有一份会话报告时：

```bash
# 1) 先用 API 拉 JSON（按需改 session / run）
# 2) 再渲染静态页
node scripts/export_insight_report_static.mjs \
  docs/examples/insight-report/sample-report.json \
  docs/examples/insight-report/index.html
```

示例里的小红书链接已剥离 `xsec_token` / `xsec_source` / `xsecappid`；正文仍请过一眼，确认没有不宜公开的个人信息。
