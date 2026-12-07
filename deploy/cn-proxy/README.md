# fnOS / 国内 NAS 安全定向代理部署指南（Tailscale + Squid 白名单）

用于让海外云主机上的 `market-radar` 安全、稳定地访问 **东方财富 / 天天基金实时估值接口**，同时将家庭 NAS 暴露面降至最低。

## 三层安全隔离
1. **网络层（Tailscale ACL）**：路由器不开任何公网端口；海外主机仅允许访问 fnOS 的 `8888` 单个端口，无法访问 fnOS 的 SSH、管理后台（5666）、SMB 等任何其他端口；fnOS **不开启** `--advertise-routes` 子网路由。
2. **应用层（Squid 严格白名单 + 防 SSRF）**：仅绑定 fnOS 的 Tailscale 内网 IP；只允许 `100.64.0.0/10` 来源的 HTTPS `CONNECT :443` 请求；只放行 `.eastmoney.com` 与 `.1234567.com.cn`，显式拒绝一切私网/回环 IP（`127.0.0.0/8`、`192.168.0.0/16`、`10.0.0.0/8`、`100.64.0.0/10`）。
3. **账号层**：Tailscale 账号开启 **2FA 双重认证** 与 **Device Approval（新设备审批）**。

---

## 部署步骤（约 5 分钟）

### 1. 在 fnOS 和海外主机安装 Tailscale
- **fnOS（国内 NAS）**：安装 Tailscale 后登录（**不要**加 `--advertise-routes`），记下内网 IP：
  ```bash
  tailscale ip -4
  # 假设输出：100.64.1.10
  ```
- **海外主机**：同样安装并登录 Tailscale。

### 2. 在 Tailscale 后台收紧权限
1. 打开 Tailscale Admin Console → **Settings → Device management**，开启 **Device approval（新设备审批）**，并确保登录账号已开启 **2FA**。
2. 打开 **Machines**，给海外主机打标签 `tag:overseas-radar`，给 fnOS 打标签 `tag:fnos-proxy`。
3. 打开 **Access Controls**，将本目录的 [tailscale-acl.hujson](tailscale-acl.hujson) 合并保存。

### 3. 在 fnOS 启动白名单代理容器
将 `deploy/cn-proxy/` 目录复制到 fnOS（例如 `/vol1/1000/docker/cn-proxy/`），创建 `.env`：
```bash
echo "TAILSCALE_IP=100.64.1.10" > .env
docker compose up -d
```

### 4. 在海外主机配置 `market-radar`
在海外主机的 `.env`（或 `k8s/configmap.yaml`）中填入：
```env
CN_DATA_SOURCE=auto
CN_HTTP_PROXY=http://100.64.1.10:8888
```
重启 `market-radar` 容器即可生效（**仅东财/天天请求走代理**，美股/港股/腾讯/Bark 仍走海外直连）。

---

## 安全验收（在海外主机执行）

```bash
# 1. 白名单域名（天天基金）必须返回 200
curl -x http://100.64.1.10:8888 -sS -o /dev/null -w "%{http_code}\n" https://fundgz.1234567.com.cn/js/020603.js

# 2. 非白名单域名（如 baidu.com）必须被 403 拦截
curl -x http://100.64.1.10:8888 -sS -o /dev/null -w "%{http_code}\n" https://www.baidu.com

# 3. 内网探测（127.0.0.1 / 192.168.x.x）必须被 403 拦截
curl -x http://100.64.1.10:8888 -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:5666

# 4. 直连 fnOS 管理端口（非 8888）必须被 Tailscale ACL 拦截超时
curl --max-time 3 http://100.64.1.10:5666
```
预期结果：`200`、`403`、`403`、连接超时。
