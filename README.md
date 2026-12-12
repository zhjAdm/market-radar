# Market Radar · 行情与估值 Bark 推送雷达

轻量、手机友好的多市场行情与估值监控服务（FastAPI + SQLite + Docker），专为 Oracle Cloud 免费主机（ARM64 / AMD64）与 iPhone **Bark** 设计。

## 功能亮点

- **混合市场支持**：A 股 / 场内 ETF（东方财富）、港股 / 美股 / 国际黄金 / 外汇汇率（Yahoo Finance）。
- **四类预警规则**：
  - 目标价突破 / 跌破提醒
  - 单日涨跌幅提醒
  - 网格交易档位提醒（基准价 + 步长 %）
  - 近 5 年历史价格分位温度计（低估区 / 高估区提醒，A 股附带实时 PE / PB）
- **防刷屏与省流**：按各市场交易时段自动轮询 + 每条规则独立冷却时间。
- **每日精简简报**：支持自定义北京时间定时发送（如 `08:00,15:10`）或手动一键发送。
- **iPhone Bark 原生推送**：支持官方 `api.day.app` 或同机 Docker 自建 `bark-server`。

## 快速部署到 Oracle 服务器

```bash
cp .env.example .env
# 修改 .env 中的 ADMIN_PASSWORD（必填）和可选 BARK_URL
vim .env

# 方式一：仅启动 Market Radar（配合官方 Bark App）
docker compose up -d --build

# 方式二：同时启动自建 bark-server
docker compose --profile bark up -d --build
```

启动后访问 `http://你的服务器IP:8088`（建议前面套 Caddy / Nginx 反代并开启 HTTPS）：
1. 在「Bark 与推送」页面填入 Bark App 里的推送链接（如 `https://api.day.app/你的Key`），点击「发送测试推送」验证；
2. 在「自选标的」页面一键添加常用标的或自定义代码与阈值；
3. 点「刷新行情」即可立即抓取最新价格和近 5 年分位。

## 本地开发与测试

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
.venv/bin/python -m market_radar
```

## 跟踪与复盘

在「我的持仓」或「自选监控」添加并启用标的即可。后台自动对收盘日线做回测，在「跟踪与复盘 → 自动回测与历史经验」查看每次判断、依据和后续表现。无需手动配置策略、模型或模拟账户。需要使用量化账本时，到「量化回测」选择包含该标的的数据快照和「自选策略」。

单进程启动后会自动积累持仓历史、跟踪模拟账户并创建本地备份。详见[使用说明、计算口径与恢复流程](docs/跟踪与复盘.md)。
