# 原生 WireGuard + Squid 白名单代理部署指南（零第三方依赖）

海外主机做 WireGuard 服务端（`10.200.0.1`），家里飞牛 fnOS 主动连过去做客户端（`10.200.0.2`）：
- 家里路由器**零开放公网端口**；
- 不依赖 Tailscale 控制面，国内 100% 稳定直连；
- 飞牛侧用 `PostUp` 防火墙规则锁死：`wg0` 网卡**只放行来自 `10.200.0.1` 的 `8888` 端口**，阻断 SSH / 5666 / SMB 等一切其他端口。

---

## 第 1 步：海外主机（服务端 `10.200.0.1`）

### 1.1 放行云主机安全组 UDP `51820`
在 Oracle Cloud / 云厂商防火墙（Security List + 本机 `iptables`/`ufw`）放行入站 **UDP `51820`**。

### 1.2 安装 WireGuard 并生成密钥
```bash
sudo apt update && sudo apt install -y wireguard
wg genkey | tee /tmp/vps_priv | wg pubkey > /tmp/vps_pub
cat /tmp/vps_priv   # 记为 <VPS私钥>
cat /tmp/vps_pub    # 记为 <VPS公钥>
```

### 1.3 创建 `/etc/wireguard/wg0.conf`
*(先等第 2 步拿到飞牛的 `<FNOS公钥>` 后填入再启动)*
```ini
[Interface]
Address = 10.200.0.1/24
ListenPort = 51820
PrivateKey = <VPS私钥>

[Peer]
PublicKey = <FNOS公钥>
AllowedIPs = 10.200.0.2/32
```

### 1.4 启动并设开机自启
```bash
sudo chmod 600 /etc/wireguard/wg0.conf
sudo systemctl enable --now wg-quick@wg0
sudo wg show
```

---

## 第 2 步：飞牛 fnOS（客户端 `10.200.0.2`）

### 2.1 安装 WireGuard 并生成密钥（SSH 登录飞牛执行）
```bash
sudo apt update && sudo apt install -y wireguard
wg genkey | tee /tmp/fnos_priv | wg pubkey > /tmp/fnos_pub
cat /tmp/fnos_priv  # 记为 <FNOS私钥>
cat /tmp/fnos_pub   # 记为 <FNOS公钥>（填回海外主机 wg0.conf）
```

### 2.2 创建 `/etc/wireguard/wg0.conf`（自带最小权限防火墙）
```ini
[Interface]
Address = 10.200.0.2/24
PrivateKey = <FNOS私钥>
# 仅允许海外主机 10.200.0.1 访问本机 wg0 的 8888 端口，其余入站全部丢弃
PostUp = iptables -I INPUT -i wg0 -j DROP; iptables -I INPUT -i wg0 -m state --state ESTABLISHED,RELATED -j ACCEPT; iptables -I INPUT -i wg0 -s 10.200.0.1 -p tcp --dport 8888 -j ACCEPT
PostDown = iptables -D INPUT -i wg0 -s 10.200.0.1 -p tcp --dport 8888 -j ACCEPT; iptables -D INPUT -i wg0 -m state --state ESTABLISHED,RELATED -j ACCEPT; iptables -D INPUT -i wg0 -j DROP

[Peer]
PublicKey = <VPS公钥>
Endpoint = <海外主机公网IP>:51820
AllowedIPs = 10.200.0.1/32
PersistentKeepalive = 25
```
> 注意：`AllowedIPs` 只写 `10.200.0.1/32`，**绝对不要写 `0.0.0.0/0`**，这样飞牛的日常上网流量不会走海外主机！

### 2.3 启动 WireGuard 并验证连通
```bash
sudo chmod 600 /etc/wireguard/wg0.conf
sudo systemctl enable --now wg-quick@wg0
ping -c 3 10.200.0.1
```

---

## 第 3 步：飞牛启动 Squid 白名单代理（仅监听 `10.200.0.2:8888`）
```bash
cd /vol1/1000/docker/cn-proxy
echo "TAILSCALE_IP=10.200.0.2" > .env
docker compose up -d
```

---

## 第 4 步：海外主机配置 `market-radar` 并验收
在海外主机 `.env` 中填入：
```env
CN_DATA_SOURCE=auto
CN_HTTP_PROXY=http://10.200.0.2:8888
```
重启 `market-radar` 后执行 4 条安全验收命令：
```bash
# 1. 白名单域名（天天基金）→ 200
curl -x http://10.200.0.2:8888 -sS -o /dev/null -w "%{http_code}\n" https://fundgz.1234567.com.cn/js/020603.js

# 2. 非白名单域名（百度）→ 403
curl -x http://10.200.0.2:8888 -sS -o /dev/null -w "%{http_code}\n" https://www.baidu.com

# 3. 内网探测（SSRF）→ 403
curl -x http://10.200.0.2:8888 -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:5666

# 4. 直连飞牛管理端口 5666 → 被 iptables 拦截超时
curl --max-time 3 http://10.200.0.2:5666
```
全部通过后记得清理临时密钥文件：`rm -f /tmp/vps_priv /tmp/vps_pub`（海外）和 `rm -f /tmp/fnos_priv /tmp/fnos_pub`（飞牛）。
