# CI/CD 工作流

[**简体中文**](README.md) | [**English**](README_en.md)

`.github/workflows/ci.yml` 和 `.github/workflows/deploy.yml` 已启用（2026-12-08）。`deploy/ci/` 下的同名文件是模板副本，修改工作流时两边要同步。

## 修改后的启用方式

如果以后重新签发凭据，仍需让 `gh` 具备 `workflow` scope：

```powershell
gh auth refresh -h github.com -s workflow
gh auth setup-git
```

然后把模板同步到 GitHub 真正读取的位置：

```powershell
Copy-Item deploy\ci\ci.yml .github\workflows\ci.yml
Copy-Item deploy\ci\deploy.yml .github\workflows\deploy.yml
git add .github/workflows/ci.yml .github/workflows/deploy.yml
git commit -m "ci: 更新云端镜像构建与手动部署"
git push main main
```

## 工作流内容

- `ci.yml`：单测、编译检查、构建 `deploy/Dockerfile.web`，非 PR 推送 GHCR。
- `deploy.yml`：手动触发，通过 SSH 执行服务器上的 `deploy/docker-update.sh`。

完整说明见 `docs/docker-cicd.md`。
