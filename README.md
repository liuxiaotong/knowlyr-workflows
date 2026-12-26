# knowlyr-workflows

Reusable GitHub Actions deployment workflows and unified deploy receipt/notification scripts.

## Workflows

### v2 (Recommended)

| Workflow | Purpose |
| --- | --- |
| `.github/workflows/reusable-deploy-python-v2.yml` | Release-directory Python deployment with per-release `.venv`, atomic `current` symlink switch, mandatory pinned `known_hosts`, configurable non-root user, optional host `flock`, pre-migration SQLite/PostgreSQL backup hooks, retry + public health checks, automatic rollback with post-rollback re-verification, and unified receipts |
| `.github/workflows/reusable-deploy-nextjs-v2.yml` | Zero-downtime dual-slot blue/green (or `release-symlink`) Next.js standalone deployment with pinned `known_hosts`, configurable non-root user, optional host `flock`, Nginx upstream atomic switch + `nginx -t` guardrail, public verification, failure rollback, and unified receipts |
| `.github/workflows/reusable-rollback-v2.yml` | One-click confirmation-gated rollback workflow supporting both `release-symlink` and `blue-green` layouts with host `flock`, health verification, and unified rollback receipts |

All v2 workflows enforce `concurrency.cancel-in-progress: false` so merge-to-main deployments queue serially and never abort an in-flight migration or traffic switch.

See [docs/v2-migration-and-usage.md](docs/v2-migration-and-usage.md) for copy-pasteable caller templates (`deploy.yml` and `rollback-prod.yml`), server-side prerequisites, and v1 → v2 migration steps.

### v1 (Legacy, Backwards Compatible)

Existing v1 workflows remain unchanged to preserve compatibility for current callers:

- `.github/workflows/reusable-deploy-python.yml`
- `.github/workflows/reusable-deploy-nextjs.yml`
- `.github/workflows/reusable-deploy-static.yml`
- `.github/workflows/reusable-publish-pypi.yml`

## Unified Receipt & Notification Scripts

- `scripts/deploy/write_report.py` — Generates structured `deploy-report.json`, Markdown summaries (`deploy-report.md`), and channel-ready text payloads (environment badge, PR/commit details, actor, duration, backup summary, and one-click rollback hints).
- `scripts/deploy/notify_report.py` — Delivers native interactive Feishu cards (via custom bot webhook or Open API) and optional internal receipt cards with non-fatal error handling and `--dry-run` support.
- `scripts/ci/check_tree_sha_dedup.py` — Fail-closed `push: main` duplicate-CI guard: skips redundant unit tests only when the pushed commit matches a green PR within 2 hours with an identical Git Tree SHA (including merge-test tree ancestry proof) and unchanged workflow files; unconditionally refuses to skip deploy/release/security workflows.

## Local Validation

```bash
go run github.com/rhysd/actionlint/cmd/actionlint@v1.7.7 -shellcheck=
python3 -m py_compile scripts/deploy/write_report.py scripts/deploy/notify_report.py
python3 -m unittest discover -s tests -p 'test_*.py'
```
