# CI/CD 工作流

[**简体中文**](README.md) | [**English**](README_en.md)

`deploy/ci/ci.yml` 是 `.github/workflows/ci.yml` 的模板副本，修改 CI 时两边必须保持字节一致。

> **当前状态（v0.10.40-dev 起）**：项目唯一支持的部署方式是**源码部署**。按维护者决定，CI 已收紧：
> - `ci.yml` **只保留 `test` job**（轻量单测 + Python 编译检查），已删除自动构建并推送 `caos-web:latest` 的 `docker` job；
> - `permissions` 仅保留 `contents: read`（去掉 `packages: write`），CI 令牌在权限层无法写入 GHCR；
> - `Deploy Cloud`（原 `.github/workflows/deploy.yml`）已**移出 `.github/workflows/` 并彻底禁用**，GitHub Actions 页面不再显示该工作流，无法手动或自动触发；
> - 历史部署工作流仅归档在 `deploy/ci/deploy.yml.disabled`（扩展名为 `.disabled`，不会被 Actions 加载），**请勿把它复制回 `.github/workflows/`**。Docker 配置未适配当前双 ini 与 `launch.py` 机制，未经实测验证，切勿用于生产。

## 同步 CI 模板（如确需修改单测范围）

`ci.yml` 修改时必须同步两处文件，切勿恢复 `docker` 自动推送或复制 `deploy.yml.disabled`：

```powershell
Copy-Item .github\workflows\ci.yml deploy\ci\ci.yml
git add .github/workflows/ci.yml deploy/ci/ci.yml
git commit -m "ci: 更新单元测试与编译检查范围"
git push main main
```

若以后确需重新启用 Docker 镜像发布或 SSH 部署，须先完整验证 Docker 运行环境与双 ini 兼容性，并由维护者显式审核后手工新建工作流文件，不要直接恢复归档文件。

完整背景与历史说明见 [`docs/docker-cicd.md`](../../docs/docker-cicd.md)。
