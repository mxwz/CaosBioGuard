# CI/CD workflows

`.github/workflows/ci.yml` and `.github/workflows/deploy.yml` are enabled (2026-12-08). The same-named files under `deploy/ci/` are template copies, so keep both sides in sync when editing workflows.

[**简体中文**](README.md) | [**English**](README_en.md)

## Re-enabling after changes

If credentials are reissued later, `gh` still needs the `workflow` scope:

```powershell
gh auth refresh -h github.com -s workflow
gh auth setup-git
```

Then sync the templates to the location GitHub actually reads:

```powershell
Copy-Item deploy\ci\ci.yml .github\workflows\ci.yml
Copy-Item deploy\ci\deploy.yml .github\workflows\deploy.yml
git add .github/workflows/ci.yml .github/workflows/deploy.yml
git commit -m "ci: update cloud image build and manual deployment"
git push main main
```

## What the workflows do

- `ci.yml`: unit tests, compile check, build `deploy/Dockerfile.web`, push to GHCR on non-PR runs.
- `deploy.yml`: manually triggered, runs `deploy/docker-update.sh` on the server over SSH.

Full documentation in `docs/docker-cicd_en.md`.
