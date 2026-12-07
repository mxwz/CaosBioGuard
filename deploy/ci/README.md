# CI/CD 工作流模板

这两个文件是已经验证过 YAML 的 GitHub Actions 模板。GitHub 对“创建/更新 workflow 文件”的凭据额外要求 `workflow` scope；当前仓库用的 SSH/OAuth 凭据没有该 scope，直接推 `.github/workflows/` 会被整段拒绝。

## 启用方式

先在仓库根目录让 `gh` 取得 `workflow` scope：

```powershell
gh auth refresh -h github.com -s workflow
gh auth setup-git
```

然后把模板复制到 GitHub 真正读取的位置：

```powershell
New-Item -ItemType Directory -Force .github\workflows | Out-Null
Copy-Item deploy\ci\ci.yml .github\workflows\ci.yml
Copy-Item deploy\ci\deploy.yml .github\workflows\deploy.yml
git add .github\workflows\ci.yml .github\workflows\deploy.yml
git commit -m "ci: 启用云端镜像构建与手动部署"
git push https://github.com/mxwz/CaosBioGuard.git main
```

如果 HTTPS 被网络阻断，需要先让推送通道可用；SSH deploy key 通常没有 `workflow` scope，不能替代这一步。

## 工作流内容

- `ci.yml`：单测、编译检查、构建 `deploy/Dockerfile.web`，非 PR 推送 GHCR。
- `deploy.yml`：手动触发，通过 SSH 执行服务器上的 `deploy/docker-update.sh`。

完整说明见 `docs/docker-cicd.md`。
