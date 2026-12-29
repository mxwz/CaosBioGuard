# CI/CD workflows

[**简体中文**](README.md) | [**English**](README_en.md)

`deploy/ci/ci.yml` is the template copy of `.github/workflows/ci.yml`; keep both byte-identical when editing CI.

> **Current status (since v0.10.40-dev)**: **Source deployment** is the only supported deployment method. Per maintainer decision, CI has been locked down:
> - `ci.yml` keeps **only the `test` job** (lightweight unit tests + Python compile check). The `docker` job that automatically built and pushed `caos-web:latest` has been removed;
> - `permissions` is restricted to `contents: read` (`packages: write` removed), so the CI token cannot write to GHCR;
> - **`Deploy Cloud`** (formerly `.github/workflows/deploy.yml`) has been **removed from `.github/workflows/` and disabled**. It no longer appears in GitHub Actions and cannot be triggered manually or automatically;
> - The historical workflow is archived at `deploy/ci/deploy.yml.disabled` (`.disabled` suffix, never loaded by Actions). **Do NOT copy it back into `.github/workflows/`**. Docker configs have not been aligned with split ini files and `launch.py` and remain unverified.

## Syncing the CI template (if changing test scope)

```powershell
Copy-Item .github\workflows\ci.yml deploy\ci\ci.yml
git add .github/workflows/ci.yml deploy/ci/ci.yml
git commit -m "ci: update unit test and compile check scope"
git push main main
```

Do not restore automatic `latest` pushes or copy `deploy.yml.disabled` back into `.github/workflows/`.

See [`docs/docker-cicd_en.md`](../../docs/docker-cicd_en.md) for historical background.
