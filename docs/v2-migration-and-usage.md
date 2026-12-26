# v2.0.0 Migration & Usage Guide

This guide documents the v2 reusable deployment and rollback workflows in `knowlyr-workflows`.

## What Changed from v1 to v2

| Capability | v1 (`reusable-deploy-*.yml`) | v2 (`reusable-*-v2.yml`) |
| --- | --- | --- |
| Concurrency safety | Caller-defined | Enforced `cancel-in-progress: false` (serial queue; deploy and rollback share default group) |
| SSH host verification | Runtime `ssh-keyscan` (TOFU) | Mandatory pinned `SSH_KNOWN_HOSTS` secret; fails closed if missing/invalid |
| SSH user | Hardcoded `root` | Configurable `deploy_user` (default `deploy`) + optional `sudo -n systemctl` |
| Host-level mutual exclusion | Optional `host_lock_path` (Python/Static only) | Optional `host_lock_path` + `host_lock_wait_seconds` across Python, Next.js, and Rollback |
| Release layout | In-place `rsync --delete` + `.prev` copy (or stop-service rsync) | Immutable `releases/<ts>-<sha>` + per-release `.venv` + atomic `current` symlink (or dual-slot blue/green) |
| Pre-migration backups | Manual script only | Built-in WAL-safe SQLite online hot backup (`sqlite3.Connection.backup()` + `integrity_check` + gzip), `pg_dump -Fc`, or custom `backup_command` |
| Health checks | Single sleep + single `curl` | Local systemd + HTTP retry polling (fail-fast on 401/403/404) + custom probe + optional external runner `public_health_url` check |
| Rollback | `.prev` restore without re-check | Automatic rollback with post-rollback health re-verification + dedicated `reusable-rollback-v2.yml` |
| Receipts & notifications | Legacy text/card fields | Environment badge, PR/commit link, actor, duration, backup summary, one-click rollback command/link, plus direct runner Feishu webhook/Open API delivery |

> **Backwards compatibility**: All v1 workflows remain untouched. Existing callers can migrate one repository at a time and pin to `@v2.0.0` (or a full 40-character commit SHA) once ready.

---

## 1. Server-Side Prerequisites

### A. Directory Layout

For a service deployed to `/srv/my-api`:

```text
/srv/my-api/
├── current -> /srv/my-api/releases/20261219T093000Z-abcdef0
├── releases/
│   ├── 20261218T110000Z-1234567/
│   └── 20261219T093000Z-abcdef0/
├── shared/
│   ├── .env          # chmod 600, managed out-of-band
│   └── data/         # optional persistent runtime data
├── slots/            # created automatically for blue-green mode (blue, green)
└── backups/          # chmod 700, created automatically for pre-migration backups
```

Point your systemd unit at `/srv/my-api/current` (for example `WorkingDirectory=/srv/my-api/current` and `ExecStart=/srv/my-api/current/.venv/bin/uvicorn ...`), or for blue/green Next.js services, point `my-web-blue.service` at `/srv/my-web/slots/blue` (port `3001`) and `my-web-green.service` at `/srv/my-web/slots/green` (port `3002`).

### B. Non-Root Deploy User & Minimal Sudoers

Create a dedicated non-root user (for example `deploy`) that owns `/srv/<service>` and grant only the exact service restart / Nginx reload commands required in `/etc/sudoers.d/deploy`:

```sudoers
deploy ALL=(root) NOPASSWD: /usr/bin/systemctl restart my-api.service, /usr/bin/systemctl is-active my-api.service, /usr/bin/journalctl -u my-api.service *
deploy ALL=(root) NOPASSWD: /usr/bin/systemctl restart my-web-blue.service, /usr/bin/systemctl restart my-web-green.service, /usr/bin/systemctl stop my-web-blue.service, /usr/bin/systemctl stop my-web-green.service, /usr/bin/systemctl is-active my-web-blue.service, /usr/bin/systemctl is-active my-web-green.service
deploy ALL=(root) NOPASSWD: /usr/sbin/nginx -t, /usr/bin/systemctl reload nginx
```

If using a shared host lock path such as `/var/lock/deploy-host.lock`, ensure the deploy user can open and lock that file (for example via a shared `deploy` group with `0664` on the lock file and `0775` on its directory).

### C. Generating Pinned `SSH_KNOWN_HOSTS`

Generate and verify the host key fingerprint out-of-band before storing it in the repository's `SSH_KNOWN_HOSTS` secret:

```bash
ssh-keyscan -t ed25519 -p 22 <host-or-ip>
# Compare the fingerprint with: ssh-keygen -lf <(ssh-keyscan -t ed25519 <host-or-ip>)
```

---

## 2. Caller Templates

> Pin callers to an immutable tag (`@v2.0.0`) or full commit SHA (`@<40-char-sha>`). When pinning by commit SHA, also pass `workflows_ref: <40-char-sha>` so helper scripts match the exact workflow revision.
>
> **Important — Avoid Caller Top-Level `concurrency:` Deadlock**: All v2 reusable workflows already declare job-level `concurrency` with `cancel-in-progress: false` (keyed by `with.concurrency_group` or the default `deploy-<environment>-<repository>-<service_name>`). **Do NOT declare a top-level `concurrency:` block in your caller workflow that reuses the same group name** — GitHub Actions will immediately deadlock the run at 0s (`steps: []`) because the outer workflow run holds the concurrency lock that the called reusable job tries to acquire. Instead, omit top-level `concurrency:` in the caller and pass the same `with.concurrency_group` to both `deploy.yml` and `rollback-prod.yml`.
>
> **Optional LLM Release Note Summarization**: If you pass `RELEASE_NOTE_LLM_API_KEY`, configure an OpenAI-compatible `http(s)://` endpoint via `with.release_note_llm_base_url` or repository variable `vars.RELEASE_NOTE_LLM_BASE_URL` (or `RELEASE_NOTE_LLM_DEFAULT_BASE_URL` / `OPENAI_BASE_URL` / `LLM_PROXY_BASE_URL` when invoking `write_report.py` directly). If the base URL is unset, blank, or invalid, `write_report.py` safely skips LLM summarization and falls back to commit body / commit subject release notes without failing the deploy report step.

### A. Python Service (`deploy.yml` — merge to `main` auto-deploy)

```yaml
name: Deploy Production

on:
  push:
    branches: [main]
  workflow_dispatch:

jobs:
  deploy:
    uses: liuxiaotong/knowlyr-workflows/.github/workflows/reusable-deploy-python-v2.yml@v2.0.0
    with:
      environment: production
      summary_subject: My API
      concurrency_group: deploy-prod-my-api
      app_dir: /srv/my-api
      service_name: my-api.service
      deploy_user: deploy
      health_url: http://127.0.0.1:8000/healthz
      public_url: https://api.example.com
      public_health_url: https://api.example.com/healthz
      shared_links: ".env,data"
      # Optional P1.2 content-addressed venv reuse (<app_dir>/shared/venvs/<hash>):
      # Set venv_strategy: shared-hashed to symlink immutable shared venvs across releases
      # when lock/requirements files are unchanged (instant rollback: switch back to per-release).
      # venv_strategy: shared-hashed
      # venv_hash_files: "requirements.txt,uv.lock,pyproject.toml"
      # venv_use_uv: true
      install_command: "pip install --no-cache-dir -r requirements.txt"
      # Enable ONE of the built-in backup hooks when database state exists:
      # pg_backup_dsn_env: DATABASE_URL
      # sqlite_backup_db_path: /srv/my-api/shared/data/app.db
      run_migrations: true
      migration_command: "alembic upgrade head"
      host_lock_path: /var/lock/deploy-host.lock
      host_lock_wait_seconds: 300
      keep_releases: 5
      rollback_workflow_file: rollback-prod.yml
      rollback_confirm_token: ROLLBACK-MY-API
      # Optional: configure if passing RELEASE_NOTE_LLM_API_KEY
      # release_note_llm_base_url: https://llm.example.com/v1
      notify_feishu: true
    secrets:
      SSH_KEY: ${{ secrets.SSH_KEY }}
      SSH_HOST: ${{ secrets.SSH_HOST }}
      SSH_KNOWN_HOSTS: ${{ secrets.SSH_KNOWN_HOSTS }}
      FEISHU_WEBHOOK_URL: ${{ secrets.FEISHU_WEBHOOK_URL }}
      FEISHU_WEBHOOK_SECRET: ${{ secrets.FEISHU_WEBHOOK_SECRET }}
```

### B. Next.js Dual-Slot Blue/Green (`deploy-web.yml`)

```yaml
name: Deploy Web Production

on:
  push:
    branches: [main]
  workflow_dispatch:

jobs:
  deploy:
    uses: liuxiaotong/knowlyr-workflows/.github/workflows/reusable-deploy-nextjs-v2.yml@v2.0.0
    with:
      environment: production
      summary_subject: My Web App
      concurrency_group: deploy-prod-my-web
      deploy_strategy: blue-green
      app_dir: /srv/my-web
      service_name: my-web
      blue_service_name: my-web-blue.service
      green_service_name: my-web-green.service
      blue_port: 3001
      green_port: 3002
      health_path: /
      upstream_config_path: /etc/nginx/upstreams/my-web.conf
      upstream_name: my_web_upstream
      public_url: https://app.example.com
      public_health_url: https://app.example.com/
      deploy_user: deploy
      node_version: 22
      working_directory: "."
      shared_links: ".env"
      host_lock_path: /var/lock/deploy-host.lock
      host_lock_wait_seconds: 300
      keep_releases: 5
      stop_previous_slot: false
      rollback_workflow_file: rollback-prod.yml
      rollback_confirm_token: ROLLBACK-MY-WEB
      notify_feishu: true
    secrets:
      SSH_KEY: ${{ secrets.SSH_KEY }}
      SSH_HOST: ${{ secrets.SSH_HOST }}
      SSH_KNOWN_HOSTS: ${{ secrets.SSH_KNOWN_HOSTS }}
      FEISHU_WEBHOOK_URL: ${{ secrets.FEISHU_WEBHOOK_URL }}
      FEISHU_WEBHOOK_SECRET: ${{ secrets.FEISHU_WEBHOOK_SECRET }}
```

### C. One-Click Rollback (`rollback-prod.yml`)

Place this file in `.github/workflows/rollback-prod.yml` in any service repository. Leave `target_release` blank to automatically switch back to the most recent previous release, or specify an exact release ID from `<app_dir>/releases/`.

```yaml
name: Rollback Production

on:
  workflow_dispatch:
    inputs:
      target_release:
        description: "Optional release ID under <app_dir>/releases/ (blank = previous release)"
        required: false
        type: string
        default: ""
      confirm:
        description: "Type ROLLBACK-MY-API to confirm production rollback"
        required: true
        type: string

jobs:
  rollback:
    uses: liuxiaotong/knowlyr-workflows/.github/workflows/reusable-rollback-v2.yml@v2.0.0
    with:
      environment: production
      summary_subject: My API
      concurrency_group: deploy-prod-my-api
      deploy_strategy: release-symlink # or blue-green for Next.js dual-slot
      app_dir: /srv/my-api
      service_name: my-api.service
      deploy_user: deploy
      health_url: http://127.0.0.1:8000/healthz
      public_url: https://api.example.com
      public_health_url: https://api.example.com/healthz
      host_lock_path: /var/lock/deploy-host.lock
      host_lock_wait_seconds: 300
      target_release: ${{ inputs.target_release }}
      confirm: ${{ inputs.confirm }}
      expected_confirm: ROLLBACK-MY-API
      notify_feishu: true
    secrets:
      SSH_KEY: ${{ secrets.SSH_KEY }}
      SSH_HOST: ${{ secrets.SSH_HOST }}
      SSH_KNOWN_HOSTS: ${{ secrets.SSH_KNOWN_HOSTS }}
      FEISHU_WEBHOOK_URL: ${{ secrets.FEISHU_WEBHOOK_URL }}
      FEISHU_WEBHOOK_SECRET: ${{ secrets.FEISHU_WEBHOOK_SECRET }}
```

Trigger from CLI in one command:

```bash
gh workflow run rollback-prod.yml -R <owner>/<repo> -f confirm=ROLLBACK-MY-API
```

> **Database migration safety rule (Expand-Contract)**: `reusable-rollback-v2.yml` intentionally rolls back **application code only** and never runs `alembic downgrade` or destructive database restores. Always keep database migrations forward-compatible with the previous release during rollout windows.

---

## 3. Unified Feishu Notification Delivery Modes

`notify_report.py` supports two clean delivery modes when `notify_feishu: true`:

1. **Direct runner delivery (recommended)**: Provide either `FEISHU_WEBHOOK_URL` (plus optional `FEISHU_WEBHOOK_SECRET` for HMAC-SHA256 signing) **or** `FEISHU_APP_ID` + `FEISHU_APP_SECRET` + `FEISHU_RECEIVE_ID` as workflow secrets. Notifications are sent directly from the GitHub Actions runner with zero server-side config coupling.
2. **Remote host delivery (legacy compatible)**: Leave the direct Feishu secrets empty and pass `notify_feishu_config_path` (plus optional `notify_feishu_bot_id`) pointing to a bot config YAML on the target host.

---

## 4. Step-by-Step v1 → v2 Migration Checklist

1. Create the non-root deploy user and minimal `/etc/sudoers.d/deploy` policy on the target host.
2. Prepare `<app_dir>/{releases,shared,backups}` and move `.env` / persistent runtime files into `<app_dir>/shared/`.
3. Seed the first release directory and point `<app_dir>/current` to it, then update the systemd unit to reference `<app_dir>/current`.
4. Add the verified `SSH_KNOWN_HOSTS` repository secret.
5. Switch `.github/workflows/deploy.yml` to `reusable-deploy-python-v2.yml@v2.0.0` (or `reusable-deploy-nextjs-v2.yml@v2.0.0`) and add `.github/workflows/rollback-prod.yml`.
6. Verify one end-to-end deployment receipt and test a dry or staging rollback before retiring the legacy in-place directory.
