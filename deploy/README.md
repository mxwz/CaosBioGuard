# Docker / Compose 部署

[**简体中文**](README.md) | [**English**](README_en.md)

完整说明见 [docs/docker-cicd.md](../docs/docker-cicd.md)。这里只保留最短入口。

## 云端 Web

```bash
cp .env.example .env
# 编辑 .env：MySQL 密码、Fernet key、Token、HMAC secret、cloud_id
docker compose up -d --build web

# 首次登录密码
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

默认访问 `http://127.0.0.1:6100/`。需要局域网/外部访问，把 `.env` 的
`WEB_BIND_ADDRESS` 改成 `0.0.0.0`，并只放行必要来源；公网加 HTTPS 反向代理。

容器内配置在 `/data/cloud.ini`（云端）或 `/data/edge.ini`（边缘），持久化在 `caos_config` 卷；已有配置不会被
环境变量覆盖。`dd/`、人脸图片、上传文件和日志仍 bind mount 到宿主机。

## 边缘端（实验性）

```bash
export DISPLAY=:0
xhost +local:docker
docker compose --profile edge up -d --build edge
```

真实摄像头、电锁、X11/Wayland 桌面终端优先原生部署，不要依赖 Docker Desktop
透传。生产边缘用 `deploy/pi/run_all.sh` 或 PyInstaller 包。

## 常用命令

```bash
docker compose logs -f web
docker compose exec web sed -n '1,120p' /data/cloud.ini
docker compose down          # 保留 mysql_data / caos_config / dd
docker compose down -v       # 连数据库和配置卷一起删除（谨慎）
```

## CI/CD

- `.github/workflows/ci.yml`：单测 + 构建云端镜像 + 推送 GHCR；
- `.github/workflows/deploy.yml`：手动触发 SSH 更新服务器；
- `deploy/docker-update.sh`：服务器端 pull + up。

服务器拉 GHCR 镜像前先登录一次，并在 `.env` 设置
`CAOS_WEB_IMAGE=ghcr.io/<owner>/<repo>/caos-web:<tag>`。

