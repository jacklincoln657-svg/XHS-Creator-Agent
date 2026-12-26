# legacy scripts（非产品主路径）

从仓库根迁入，供手工排障；**不是** pytest 收集目标。

| 文件 | 用途 | 运行方式 |
|------|------|----------|
| `debug_feishu.py` | 飞书权限诊断 | 在仓库根：`python scripts/legacy/debug_feishu.py` |
| `test_crawler.py` | 手工爬虫试跑 | 在仓库根：`python scripts/legacy/test_crawler.py` |
| `CrawlData_to_FeishiList.py` | 旧：爬取 JSON → 飞书表 | 含历史绝对路径，需按本机改 `JSON_PATH` |
| `GeneratedNote_to_FeishuList.py` | 旧：生成笔记 → 飞书发布表 | 在仓库根执行 |

`load_dotenv()` 依赖仓库根 `.env`；请在仓库根执行。
