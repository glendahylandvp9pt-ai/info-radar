# 信息雷达（DeployVera 免费容器版）

零依赖 Python 标准库单文件应用：多信源并行抓取 → 缓存 → 多宫格 HTML + `/api.json`。

## 信源（11 段）
AIHOT / 资源雷达 / ai-hot-nav / GitHub 最新 star / itc 趋势榜 / 小互 RSS /
HelloGitHub / tgmeng / ai-daily-xmon X日报 / yupi三源(HN·B站·微博) / Tavily 通用搜索。
过滤与 S/A/B 定级、跨源标题去重移植自原 track.py。

## 运行
```bash
docker build -t info-radar . && docker run -p 8000:8000 info-radar
# 或直接：PORT=8000 python3 server.py
```

## 环境变量（密钥只走 env，不入代码）
- `PORT` 监听端口（默认 8000）
- `TAVILY_KEYS` Tavily key，逗号分隔多把轮换；不配则该段报错跳过
- `TGMENG_KEY` tgmeng 开放平台 key；不配则该段跳过
- `AIHOT_ACTOR` AIHOT actor id（可选）
- `GITHUB_USER` star 榜账号
- `HOTNAV_DATA_URL` ai-hot-nav 的 data.js 地址
- `ACCESS_TOKEN` 可选访问令牌，设置后需 `?token=…` 首次访问
- `REFRESH_INTERVAL` 全量刷新秒（默认 1800）
- `TAVILY_INTERVAL` Tavily 节流秒（默认 43200，省额度）

## 接口
- `/` 多宫格页面（关键词过滤、手动刷新带 5 分钟冷却）
- `/api.json` 结构化数据
- `/health` 健康检查
