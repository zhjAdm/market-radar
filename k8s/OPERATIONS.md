# Market Radar · Oracle Cloud 原生 K8s 部署与运维手册

本文档记录从代码构建、原生 Kubernetes（`kubeadm`）部署，到 **Cloudflare + Caddy + vmess 三层安全访问** 的完整操作流程与日常运维命令。

---

## 架构总览

```mermaid
flowchart LR
  U["手机 / 电脑<br/>(需连接 vmess)"] -->|HTTPS| CF["Cloudflare 边缘<br/>① 小黄云隐藏源站 IP<br/>② WAF 仅放行服务器出站 IP<br/>③ 注入 X-Origin-Secret"]
  CF -->|HTTPS :443| CD["Oracle 服务器 Caddy<br/>④ 校验 X-Origin-Secret<br/>⑤ 自动管理 TLS 证书"]
  CD -->|127.0.0.1:30088| SVC["K8s Service (NodePort)"]
  SVC --> POD["Market Radar Pod<br/>FastAPI + 量化策略引擎"]
  POD --> PVC["PVC (local-path 1Gi)<br/>/app/data/radar.db"]
  POD -->|预警 / 简报| BARK["iPhone Bark"]
```

---

## 一、CI/CD：GitHub Actions 构建并推送到阿里云 ACR

工作流文件位于 `.github/workflows/docker.yml`，每次推送到 `main` 分支（或手动触发）会自动构建 `linux/amd64` + `linux/arm64` 双架构镜像并推送到阿里云 ACR。

### 1. 阿里云 ACR 准备
1. 开通阿里云「容器镜像服务 ACR」个人版（免费）。
2. **访问凭证**：设置固定密码，记下登录用户名和固定密码。
3. **命名空间**：新建命名空间（全小写），**开启「自动创建仓库」**（或手动创建名为 `market-radar` 的本地仓库）。

### 2. GitHub 仓库 Secrets 配置
进入 GitHub 仓库 → **Settings → Secrets and variables → Actions → New repository secret**，添加 4 项：

| Secret 名称 | 说明 | 示例 |
| :--- | :--- | :--- |
| `ACR_REGISTRY` | 阿里云 ACR 公网域名（不含 `https://` 和 `/`） | `registry.cn-hangzhou.aliyuncs.com` |
| `ACR_NAMESPACE` | 命名空间名称（全小写） | `my-apps` |
| `ACR_USERNAME` | ACR 访问凭证登录用户名 | `xxx` |
| `ACR_PASSWORD` | ACR 访问凭证固定密码 | `******` |

### 3. 触发构建
```bash
cd /Users/zhjadm/develop/market-radar
git add .
git commit -m "your message"
git push
```
在 GitHub 仓库 **Actions** 页面确认构建推送成功。

---

## 二、服务器底座：Oracle Cloud 安装原生 K8s（`kubeadm`）

> 适用系统：Ubuntu（ARM64 / AMD64），建议配置 ≥ 2 核 2GB 内存。

### 1. 系统准备（关 swap + 内核转发 + conntrack）
```bash
sudo swapoff -a
sudo sed -i '/ swap / s/^/#/' /etc/fstab

cat <<EOF | sudo tee /etc/modules-load.d/k8s.conf
overlay
br_netfilter
EOF
sudo modprobe overlay
sudo modprobe br_netfilter

cat <<EOF | sudo tee /etc/sysctl.d/k8s.conf
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
EOF
sudo sysctl --system
```

### 2. 安装 `containerd` 与 `kubeadm / kubelet / kubectl`（v1.31）
```bash
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -y
sudo apt-get install -y containerd conntrack apt-transport-https ca-certificates curl gpg

sudo mkdir -p /etc/containerd
containerd config default \
  | sed 's/SystemdCgroup = false/SystemdCgroup = true/' \
  | sed 's|registry.k8s.io/pause:3.8|registry.k8s.io/pause:3.10|' \
  | sudo tee /etc/containerd/config.toml > /dev/null
sudo systemctl restart containerd && sudo systemctl enable containerd

sudo mkdir -p -m 755 /etc/apt/keyrings
curl -fsSL https://pkgs.k8s.io/core:/stable:/v1.31/deb/Release.key \
  | sudo gpg --dearmor --yes -o /etc/apt/keyrings/kubernetes-apt-keyring.gpg
echo 'deb [signed-by=/etc/apt/keyrings/kubernetes-apt-keyring.gpg] https://pkgs.k8s.io/core:/stable:/v1.31/deb/ /' \
  | sudo tee /etc/apt/sources.list.d/kubernetes.list > /dev/null

sudo apt-get update -y
sudo apt-get install -y kubelet kubeadm kubectl
sudo apt-mark hold kubelet kubeadm kubectl
```

### 3. 初始化单节点集群 + 网络与存储插件
```bash
sudo kubeadm init --pod-network-cidr=10.244.0.0/16

mkdir -p "$HOME/.kube"
sudo cp /etc/kubernetes/admin.conf "$HOME/.kube/config"
sudo chown "$(id -u):$(id -g)" "$HOME/.kube/config"
chmod 600 "$HOME/.kube/config"

# 去掉单节点污点，允许调度业务 Pod
kubectl taint nodes --all node-role.kubernetes.io/control-plane- || true

# 网络插件 Flannel
kubectl apply -f https://github.com/flannel-io/flannel/releases/latest/download/kube-flannel.yml

# 本地存储插件 local-path（供 SQLite PVC 使用）
kubectl apply -f https://raw.githubusercontent.com/rancher/local-path-provisioner/master/deploy/local-path-storage.yaml
kubectl patch storageclass local-path \
  -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'

# 验证集群就绪
kubectl wait --for=condition=Ready node --all --timeout=180s
kubectl get nodes -o wide
kubectl get pods -A
```

> **安全提醒**：Oracle 云安全列表中**不要**放行 `6443`、`10250`、`30088` 等 K8s 端口，仅保留必要的 `22` / `80` / `443`。

---

## 三、部署 Market Radar 到 K8s

将最上方 6 个变量改为实际值后，在服务器执行：

```bash
# ===== 1. 填入实际配置 =====
ACR_REGISTRY="registry.cn-hangzhou.aliyuncs.com"
ACR_NAMESPACE="你的命名空间"
ACR_USERNAME="你的ACR用户名"
ACR_PASSWORD="你的ACR固定密码"
ADMIN_PASSWORD="你的Web管理强密码"
BARK_URL="https://api.day.app/你的Bark设备Key"

# ===== 2. 创建 Namespace 与 Secret =====
kubectl create namespace market-radar --dry-run=client -o yaml | kubectl apply -f -

kubectl -n market-radar create secret docker-registry acr-secret \
  --docker-server="$ACR_REGISTRY" \
  --docker-username="$ACR_USERNAME" \
  --docker-password="$ACR_PASSWORD" \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n market-radar create secret generic market-radar-secret \
  --from-literal=ADMIN_PASSWORD="$ADMIN_PASSWORD" \
  --from-literal=BARK_URL="$BARK_URL" \
  --dry-run=client -o yaml | kubectl apply -f -

# ===== 3. 应用 ConfigMap / PVC / Deployment / Service =====
cat <<EOF | kubectl apply -f -
apiVersion: v1
kind: ConfigMap
metadata:
  name: market-radar-config
  namespace: market-radar
data:
  DATA_DIR: "/app/data"
  PORT: "8088"
  POLL_INTERVAL_SECONDS: "60"
  TZ_OFFSET_HOURS: "8"
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: market-radar-data
  namespace: market-radar
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 1Gi
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: market-radar
  namespace: market-radar
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: market-radar
  template:
    metadata:
      labels:
        app: market-radar
    spec:
      imagePullSecrets:
        - name: acr-secret
      containers:
        - name: market-radar
          image: ${ACR_REGISTRY}/${ACR_NAMESPACE}/market-radar:latest
          imagePullPolicy: Always
          ports:
            - name: http
              containerPort: 8088
          envFrom:
            - configMapRef:
                name: market-radar-config
            - secretRef:
                name: market-radar-secret
          volumeMounts:
            - name: data
              mountPath: /app/data
          readinessProbe:
            httpGet:
              path: /healthz
              port: http
            initialDelaySeconds: 3
            periodSeconds: 10
          livenessProbe:
            httpGet:
              path: /healthz
              port: http
            initialDelaySeconds: 10
            periodSeconds: 30
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 500m
              memory: 256Mi
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: market-radar-data
---
apiVersion: v1
kind: Service
metadata:
  name: market-radar
  namespace: market-radar
spec:
  type: NodePort
  selector:
    app: market-radar
  ports:
    - name: http
      port: 8088
      targetPort: http
      nodePort: 30088
EOF
```

### 验证部署
```bash
kubectl -n market-radar rollout status deploy/market-radar
kubectl -n market-radar get all,pvc
curl -s http://127.0.0.1:30088/healthz
# 预期输出：{"status":"ok","version":"0.1.0"}
```

---

## 四、配置 HTTPS + 仅限 vmess 访问（三层防护）

### 1. Cloudflare DNS
- **DNS → 记录 → 添加记录**：类型 `A`，名称 `radar`（即 `radar.你的域名.com`），值填服务器公网 IP（`curl -4 ifconfig.me` 查看），**开启橙色小黄云（Proxied）**。

### 2. Cloudflare WAF（边缘层拦截非 vmess 流量）
- **安全性 → WAF → 自定义规则 → 创建规则**：
  - 名称：`Only vmess for radar`
  - 表达式：
    ```text
    (http.host eq "radar.你的域名.com" and ip.src ne <你的Oracle公网IP> and not starts_with(http.request.uri.path, "/.well-known/acme-challenge/"))
    ```
    > 若服务器同时启用了 IPv6，把 `ip.src ne <IPv4>` 替换为 `not ip.src in {<IPv4> <IPv6>}`。
  - 操作：**阻止（Block）** → 部署。

### 3. 生成源站校验密钥 + Cloudflare 注入请求头
在服务器生成随机密钥：
```bash
openssl rand -hex 24
```
Cloudflare 控制台 → **规则 → 转换规则 → 修改请求标头 → 创建规则**：
- 名称：`Add Origin Secret for radar`
- 匹配条件：`Hostname equals radar.你的域名.com`
- 操作：**设置静态**，标头名称 `X-Origin-Secret`，值填刚生成的 48 位随机密钥 → 部署。

### 4. 服务器 Caddy 校验并反代
在 `/etc/caddy/Caddyfile` 末尾追加：
```caddyfile
radar.你的域名.com {
    @blocked not header X-Origin-Secret <你的48位随机密钥>
    handle @blocked {
        respond 404
    }
    reverse_proxy 127.0.0.1:30088
}
```
校验并重载 Caddy：
```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

### 5. 访问验证清单
| 测试场景 | 预期结果 |
| :--- | :--- |
| 断开 vmess 访问 `https://radar.你的域名.com` | Cloudflare 拦截（`403`） |
| 绕过 Cloudflare 直连源站 IP + `Host: radar.你的域名.com` | Caddy 拦截（`404`） |
| 连接 vmess（确保客户端该域名走代理）访问 `https://radar.你的域名.com` | 正常打开 HTTPS 登录页 |

---

## 五、日常运维速查

### 1. 代码更新后升级版本
本地 `git push` 等 GitHub Actions 构建完后，在服务器执行：
```bash
kubectl -n market-radar rollout restart deploy/market-radar
kubectl -n market-radar rollout status deploy/market-radar
```

### 2. 查看状态与日志
```bash
kubectl -n market-radar get pods,svc,pvc
kubectl -n market-radar logs -f --tail=100 deploy/market-radar
kubectl -n market-radar describe pod -l app=market-radar
```

### 3. 修改登录密码或 Bark 地址
```bash
kubectl -n market-radar create secret generic market-radar-secret \
  --from-literal=ADMIN_PASSWORD='<新密码>' \
  --from-literal=BARK_URL='https://api.day.app/<新Key>' \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n market-radar rollout restart deploy/market-radar
```

### 4. 备份与恢复数据库（`radar.db`）
```bash
# 备份到宿主机当前目录
POD=$(kubectl -n market-radar get pod -l app=market-radar -o jsonpath='{.items[0].metadata.name}')
kubectl -n market-radar cp "$POD:/app/data/radar.db" "./radar-$(date +%Y%m%d).db"

# 恢复（先拷贝回去再重启 Pod）
kubectl -n market-radar cp ./radar-20261203.db "$POD:/app/data/radar.db"
kubectl -n market-radar rollout restart deploy/market-radar
```

### 5. 常见问题排查
- **Pod 报 `ImagePullBackOff`**：检查 `acr-secret` 用户名/固定密码和 `deployment.yaml` 中的镜像地址，`kubectl -n market-radar describe pod -l app=market-radar` 看 `Events`。
- **PVC 一直 `Pending`**：检查 `kubectl get sc`，确认 `local-path` 存在且标记为 `(default)`。
- **连上 vmess 访问仍报 `403`**：
  1. 检查代理客户端是否把 `radar.你的域名.com` 分流成了直连；
  2. 检查服务器出站是否走了 IPv6（`curl -6 ifconfig.me`），如有需加入 Cloudflare WAF 白名单。
- **连上 vmess 返回 `404`**：核对 Cloudflare Transform Rule 里的 `X-Origin-Secret` 值和 `Caddyfile` 里是否完全一致。
