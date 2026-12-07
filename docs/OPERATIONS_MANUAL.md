# Market Radar 操作手册（部署 · 安全代理 · 日常使用）

> 适用版本：`market-radar`（含我的持仓监控、公募 FIFO 7 天追踪、基金转换、亏损回本策略、Tailscale + Squid 东财定向代理）

---

## 一、fnOS + Tailscale 安全定向代理部署（约 5 分钟）

> **目的**：解决海外云主机访问东方财富 / 天天基金偶发 `ConnectTimeout` 问题，同时保证家里路由器**零公网端口暴露**。

### 第 1 步：在两台机器安装 Tailscale
1. **国内 fnOS（NAS）**：
   - 在 fnOS 应用中心安装 Tailscale（或 SSH 命令行安装），扫码登录账号。
   - **切记不要开启** `--advertise-routes`（不暴露家庭局域网）。
   - 查看并记下 fnOS 的 Tailscale 内网 IP：
     ```bash
     tailscale ip -4
     # 示例输出：100.64.1.10（下文以此为例，请替换为你的实际 IP）
     ```
2. **海外云主机（部署 Market Radar 的机器）**：
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```

### 第 2 步：在 Tailscale 后台开启安全加固（必做）
1. 登录 [Tailscale Admin Console](https://login.tailscale.com/admin)：
   - 确认你的登录账号（GitHub / Google / Apple）已开启 **2FA 双重认证**。
   - 进入 **Settings → Device management**，开启 **Device approval（新设备审批）**。
2. 给两台机器打标签（**Machines** → 点右侧菜单 → **Edit ACL tags**）：
   - 海外云主机打上：`tag:overseas-radar`
   - 家里 fnOS 打上：`tag:fnos-proxy`
3. 配置最小权限 ACL（**Access Controls** → 粘贴并保存仓库中 [tailscale-acl.hujson](file:///Users/zhjadm/develop/market-radar/deploy/cn-proxy/tailscale-acl.hujson) 的内容）：
   - 效果：海外主机**只能访问 fnOS 的 `8888` 端口**，无法访问 fnOS 的 SSH(22)、管理后台(5666)、SMB(445) 及其他任何设备。

### 第 3 步：在 fnOS 启动白名单 Squid 代理
1. 将仓库中的 `deploy/cn-proxy/` 目录（含 `docker-compose.yml` 和 `squid.conf`）上传到 fnOS（如 `/vol1/1000/docker/cn-proxy/`）。
2. 在该目录下创建 `.env` 文件，填入第 1 步查到的 fnOS Tailscale IP：
   ```bash
   cd /vol1/1000/docker/cn-proxy
   echo "TAILSCALE_IP=100.64.1.10" > .env
   docker compose up -d
   ```
3. 确认容器正常运行且只监听在 Tailscale IP 上：
   ```bash
   docker ps | grep market-radar-cn-proxy
   ```

### 第 4 步：海外主机接入代理并重启 Market Radar
- **Docker Compose 部署**：在海外主机的 `.env` 中增加：
  ```env
  CN_DATA_SOURCE=auto
  CN_HTTP_PROXY=http://100.64.1.10:8888
  ```
  然后重建重启：
  ```bash
  docker compose up -d --build
  ```
- **Kubernetes 部署**：修改 [k8s/configmap.yaml](file:///Users/zhjadm/develop/market-radar/k8s/configmap.yaml) 中的 `CN_HTTP_PROXY: "http://100.64.1.10:8888"` 并 `kubectl apply -f k8s/configmap.yaml && kubectl rollout restart deployment/market-radar -n market-radar`。
- *如果不想用代理*：直接配置 `CN_DATA_SOURCE=tencent`，所有 A 股与公募净值全程直连腾讯财经（毫秒级、零超时，仅无盘中基金估算）。

### 第 5 步：4 条安全验收命令（在海外主机执行）
```bash
# 1. 白名单域名（天天基金）→ 必须返回 200
curl -x http://100.64.1.10:8888 -sS -o /dev/null -w "%{http_code}\n" https://fundgz.1234567.com.cn/js/020603.js

# 2. 非白名单域名（百度）→ 必须返回 403
curl -x http://100.64.1.10:8888 -sS -o /dev/null -w "%{http_code}\n" https://www.baidu.com

# 3. 内网探测（SSRF 测试）→ 必须返回 403
curl -x http://100.64.1.10:8888 -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:5666

# 4. 直连 fnOS 管理后台（非 8888 端口）→ 必须超时被 ACL 拦截
curl --max-time 3 http://100.64.1.10:5666
```
> 全部符合 `200 / 403 / 403 / 超时` 即表示安全隔离生效。

---

## 二、日常使用操作手册

### 1. 我的持仓（已买标的监控）
- **录入持仓**：点击右上角 **「+ 记录买入」**
  - 顶部先选 **「股票 / 场内ETF」** 或 **「场外公募基金」**；
  - **股票 / ETF**：填代码、成本价、股数（支持填金额自动反算）；
  - **场外公募**：填 6 位代码、确认净值、份额（或直接填「买入金额 + 确认净值」自动算份额），**务必填准确认日期**（用于 FIFO 7 天免惩罚费计算）；
  - 设置监控线：默认 **止盈 +15% / 止损 -8% / 移动止盈回撤 5%**（可按标的性格自由修改或留空关闭）。
- **加仓 / 减仓**：点击卡片 **「加减仓」**
  - 加仓自动按加权均价重算持仓成本；
  - 场外公募会在弹窗顶部显示 **FIFO 剩余批次表**，精确列出每一笔买入何时满 7 天免 1.5% 惩罚费。
- **基金转换**（仅场外公募卡片显示）：点击 **「转换」**
  - 支持一键 **「仅转已满7天免罚份额」** 或 **「全部转出」**；
  - 填写转入基金代码、转入净值与费用，系统单事务自动扣减源基金并加仓/新建目标基金，且转入份额以转换确认日重新起算 7 天。
- **亏损诊断与回本策略**（浮亏持仓自动出现 **「回本策略」** 按钮）：
  - 查看当前亏损分级、回本所需涨幅、以及系统为你算好的 **4 套量化回本方案**（底仓做 T 降本 / 反弹分批换仓 / 严格条件左侧补仓 / 重设止损防线）；
  - 支持 **正向试算**（填补仓金额算新成本）与 **反向试算**（填想把浮亏压到 `-X%` 自动反推需补多少钱），满意后可一键 **「按此方案记录加仓」**。

### 2. 自选监控（买点盯盘）
- 点击 **「+ 自定义标的」** 或上方常用标的添加关注；
- 卡片直接展示综合评估分与买卖提示（`🟢 适合分批买入` / `⚪ 观望等待` / `🔴 偏高慎追`）；
- 点击 **「策略」** 可挂接 11 项策略模板（均线、MACD、RSI、布林带、唐奇安突破、网格、回撤加仓、智能定投等）；
- 买点触发并实际买入后，点 **「买入进持仓」** 一键转入持仓监控。

### 3. 发现新机会（推荐新标的）
- 默认勾选 **「仅看未关注的新机会」**，自动过滤掉已持仓和已自选标的；
- 顶部提供 **基金动量轮动**（自动选出强势 Top 2 或提示切短债防守，并给 MA250 定投倍率）；
- 下方 **每日机会榜单** 支持按类别筛选，每张卡均可一键 **「+ 加入自选」** 或 **「记录买入」**。

### 4. Bark 推送配置
进入 **「Bark 与推送」** 页：
- 填入 iPhone Bark App 的推送地址（如 `https://api.day.app/你的Key`），点 **「发送测试推送」** 验证；
- **持仓自动推送**（默认开启）：触及目标止盈、止损线、移动止盈、高位超买止盈、低位超卖补仓、以及公募新批次满 7 天解锁时自动推送；
- **自选买卖提示推送**：勾选 **「开启自选标的买卖提示自动推送」** 后，自选进入低位适合分批买入或高位慎追区间时自动推送；
- **每日简报**：配置北京时间定时推送（如 `08:00,15:10`），建议勾选「周末及节假日休市跳过」。

---

## 三、日常运维与排障速查

| 场景 | 操作命令 / 处理方式 |
| :--- | :--- |
| **拉取最新代码并重启（Docker）** | `git pull && docker compose up -d --build` |
| **本地 Python 启动** | `.venv/bin/python -m market_radar` |
| **运行全量自动化测试** | `.venv/bin/python -m pytest -q` |
| **查看 fnOS 代理转发日志** | `docker logs -f --tail 50 market-radar-cn-proxy` |
| **数据备份** | 备份 `data/radar.db`（用户/持仓/自选/设置/历史）与 `data/quant.db` |
| **海外主机代理断开怎么办** | 无需手动干预：东财连续超时 2 次后自动熔断 30 分钟，无缝切腾讯财经继续运行，代理恢复后自动回切 |
