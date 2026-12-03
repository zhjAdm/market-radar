# Market Radar · Kubernetes (k3s) 部署指南

使用 **k3s**（轻量级标准 Kubernetes）在 Oracle Cloud 上部署，自带 `containerd`（无需安装 Docker）、`local-path` 持久化存储和 `Traefik` Ingress，非常适合练手。

---

## 1. 安装 k3s（单节点）

```bash
curl -sfL https://get.k3s.io | sh -
# 让当前用户直接使用 kubectl（不用每次 sudo）
mkdir -p ~/.kube
sudo cp /etc/rancher/k3s/k3s.yaml ~/.kube/config
sudo chown $(id -u):$(id -g) ~/.kube/config
chmod 600 ~/.kube/config

# 验证节点就绪
kubectl get nodes
```

> 建议至少 2GB 内存的机器（如 Oracle Cloud ARM64 免费机）。

---

## 2. 创建 Namespace 与两份 Secret

```bash
kubectl apply -f k8s/namespace.yaml

# 1) 阿里云 ACR 镜像拉取凭证（私有仓库必须）
kubectl -n market-radar create secret docker-registry acr-secret \
  --docker-server=registry.cn-hangzhou.aliyuncs.com \
  --docker-username=<你的ACR用户名> \
  --docker-password='<你的ACR固定密码>'

# 2) 应用敏感配置（登录密码 + Bark 地址）
kubectl -n market-radar create secret generic market-radar-secret \
  --from-literal=ADMIN_PASSWORD='<你的强密码>' \
  --from-literal=BARK_URL='https://api.day.app/<你的Bark设备Key>'
```

---

## 3. 修改镜像地址并部署

把 `k8s/deployment.yaml` 中的 `image:` 替换为你自己的阿里云 ACR 地址，然后一键部署：

```bash
kubectl apply -f k8s/configmap.yaml
kubectl apply -f k8s/pvc.yaml
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
```

查看状态：
```bash
kubectl -n market-radar get all,pvc
kubectl -n market-radar logs -f deploy/market-radar
```

---

## 4. 放行端口并访问

- **无域名（NodePort 方式）**：在 Oracle Cloud 安全列表 + 服务器本机防火墙放行 TCP **`30088`**，访问 `http://<服务器公网IP>:30088`。
- **有域名（Ingress 方式）**：把域名 A 记录指向服务器 IP，修改 `k8s/ingress.yaml` 中的 `host`，执行 `kubectl apply -f k8s/ingress.yaml`，放行 **`80`/`443`** 端口即可。

---

## 5. 常用练手命令

```bash
# 查看 Pod 详情与事件（排错最常用）
kubectl -n market-radar describe pod -l app=market-radar

# 镜像更新后滚动重建（因 imagePullPolicy: Always，会自动拉最新 latest）
kubectl -n market-radar rollout restart deploy/market-radar

# 进入容器排查
kubectl -n market-radar exec -it deploy/market-radar -- sh

# 修改密码/配置后重新生效
kubectl -n market-radar edit configmap market-radar-config
kubectl -n market-radar rollout restart deploy/market-radar
```
