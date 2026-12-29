from __future__ import annotations

import gzip
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
V2_WORKFLOW_FILES = (
    "reusable-deploy-python-v2.yml",
    "reusable-deploy-nextjs-v2.yml",
    "reusable-rollback-v2.yml",
)


def _write_flock_shim(bin_dir: Path) -> Path:
    shim = bin_dir / "flock"
    shim.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            """\
            import fcntl
            import sys
            import time

            args = sys.argv[1:]
            wait = None
            nonblock = False
            i = 0
            while i < len(args):
                if args[i] == "-w":
                    wait = float(args[i + 1])
                    i += 2
                elif args[i] == "-n":
                    nonblock = True
                    i += 1
                else:
                    break
            if i >= len(args):
                sys.exit(2)
            fd = int(args[i])
            deadline = None if wait is None else time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    sys.exit(0)
                except BlockingIOError:
                    if nonblock or (deadline is not None and time.monotonic() >= deadline):
                        sys.exit(1)
                    time.sleep(0.05)
            """
        ),
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    script = bin_dir / name
    script.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def _extract_remote_blocks(workflow_text: str) -> list[tuple[str, str]]:
    """Extract all <<'REMOTE' blocks paired with their enclosing step name."""
    blocks: list[tuple[str, str]] = []
    lines = workflow_text.splitlines()
    current_step = "unknown"
    i = 0
    while i < len(lines):
        step_match = re.match(r"^\s*- name:\s*(.+)$", lines[i])
        if step_match:
            current_step = step_match.group(1).strip()
        if "<<'REMOTE'" in lines[i]:
            start_idx = i + 1
            body_lines: list[str] = []
            i = start_idx
            while i < len(lines) and lines[i].strip() != "REMOTE":
                # Strip the 10-space YAML run: | literal block scalar indent.
                line = lines[i]
                if line.startswith(" " * 10):
                    body_lines.append(line[10:])
                else:
                    body_lines.append(line)
                i += 1
            blocks.append((current_step, "\n".join(body_lines) + "\n"))
        i += 1
    return blocks


def _find_remote_block(workflow_name: str, step_name: str, occurrence: int = 0) -> str:
    text = (WORKFLOWS / workflow_name).read_text(encoding="utf-8")
    matches = [body for step, body in _extract_remote_blocks(text) if step == step_name]
    if len(matches) <= occurrence:
        raise AssertionError(f"Expected remote block #{occurrence} in {workflow_name}:{step_name}, found {len(matches)}")
    return matches[occurrence]


def _extract_step_run_block(workflow_name: str, step_name: str) -> str:
    """Extract the `run: |` literal block for a named workflow step."""
    lines = (WORKFLOWS / workflow_name).read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        step_match = re.match(r"^(\s*)- name:\s*(.+)$", lines[i])
        if step_match and step_match.group(2).strip() == step_name:
            i += 1
            while i < len(lines):
                if re.match(r"^\s*- name:\s*", lines[i]):
                    break
                run_match = re.match(r"^(\s*)run:\s*\|\s*$", lines[i])
                if run_match:
                    base_indent = len(run_match.group(1))
                    i += 1
                    body_lines: list[str] = []
                    block_indent: int | None = None
                    while i < len(lines):
                        line = lines[i]
                        if line.strip() == "":
                            body_lines.append("")
                            i += 1
                            continue
                        lead = len(line) - len(line.lstrip(" "))
                        if lead <= base_indent:
                            break
                        if block_indent is None:
                            block_indent = lead
                        body_lines.append(line[block_indent:] if len(line) >= block_indent else line)
                        i += 1
                    return "\n".join(body_lines) + "\n"
                i += 1
        i += 1
    raise AssertionError(f"Step {step_name!r} with run: | not found in {workflow_name}")


class V2WorkflowContractTests(unittest.TestCase):
    def test_v2_workflows_enforce_concurrency_ssh_pinning_non_root_and_host_lock(self) -> None:
        for filename in V2_WORKFLOW_FILES:
            text = (WORKFLOWS / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename):
                # 1. Concurrency must always serialize and never cancel in-progress deploys/rollbacks.
                self.assertIn("cancel-in-progress: false", text)
                self.assertNotIn("cancel-in-progress: true", text)

                # 2. Pinned known_hosts mandatory; zero TOFU ssh-keyscan or StrictHostKeyChecking=no.
                self.assertRegex(text, r"SSH_KNOWN_HOSTS:\s*\n\s*required:\s*true")
                self.assertNotIn("ssh-keyscan", text)
                self.assertNotIn("StrictHostKeyChecking=no", text)
                self.assertIn("StrictHostKeyChecking=yes", text)
                self.assertIn("UserKnownHostsFile=~/.ssh/known_hosts", text)

                # 3. Non-root deploy_user configurable; never hardcoded root@.
                self.assertRegex(text, r"deploy_user:\s*\n\s*description:[^\n]+\n\s*required:\s*false\n\s*type:\s*string\n\s*default:\s*\"deploy\"")
                self.assertNotIn("root@", text)

                # 4. Compatible optional host_lock_path / host_lock_wait_seconds inputs.
                self.assertRegex(
                    text,
                    r"host_lock_path:\s*\n\s*description:[^\n]+\n\s*required:\s*false\n\s*type:\s*string\n\s*default:\s*\"\"",
                )
                self.assertRegex(
                    text,
                    r"host_lock_wait_seconds:\s*\n\s*description:[^\n]+\n\s*required:\s*false\n\s*type:\s*number\n\s*default:\s*300",
                )

    def test_v2_workflows_and_docs_contain_no_hardcoded_private_paths_or_public_ips(self) -> None:
        files_to_check = [
            *(WORKFLOWS / f for f in V2_WORKFLOW_FILES),
            ROOT / "README.md",
            ROOT / "docs" / "v2-migration-and-usage.md",
        ]
        ipv4_re = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
        allowed_ips = {"127.0.0.1", "0.0.0.0"}

        for path in files_to_check:
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.relative_to(ROOT).as_posix()):
                # No hardcoded private config paths in v2 templates/docs.
                self.assertNotIn("/opt/", text)
                self.assertNotIn("/var/www/", text)
                # No non-loopback IPv4 addresses.
                found_ips = set(ipv4_re.findall(text)) - allowed_ips
                self.assertEqual(found_ips, set(), f"Unexpected IPv4 addresses in {path}: {found_ips}")
                # No real webhook URLs.
                self.assertNotIn("open.feishu.cn/open-apis/bot/v2/hook/", text)
                self.assertNotIn("hooks.slack.com/", text)

        doc_text = (ROOT / "docs" / "v2-migration-and-usage.md").read_text(encoding="utf-8")
        self.assertIn("Deadlock", doc_text)
        self.assertIn("with.concurrency_group", doc_text)
        self.assertNotRegex(doc_text, r"(?m)^concurrency:\s*$")

    def test_deploy_templates_use_checksum_and_no_times_with_link_dest(self) -> None:
        checks = {
            "reusable-deploy-static.yml": "rsync -avzc --no-times --no-owner --no-group --delete",
            "reusable-deploy-python-v2.yml": "rsync -azc --no-times --no-owner --no-group --delete",
            "reusable-deploy-nextjs-v2.yml": "rsync -azc --no-times --no-owner --no-group --delete",
        }
        for filename, expected_cmd in checks.items():
            text = (WORKFLOWS / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename):
                self.assertIn(expected_cmd, text)
                self.assertIn("--link-dest=", text)

    def test_python_v2_shared_hashed_uv_mirror_translation_seed_and_no_bytecode(self) -> None:
        venv_block = _find_remote_block("reusable-deploy-python-v2.yml", "Link shared paths and build per-release venv")
        with tempfile.TemporaryDirectory(prefix="v2-py-uv-") as td:
            tmp = Path(td)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_flock_shim(bin_dir)
            uv_log = tmp / "uv.log"
            _write_stub(
                bin_dir,
                "uv",
                f'''echo "uv $*" >> "{uv_log}"
if [ "$1" = "venv" ]; then
  target="${{@: -1}}"
  mkdir -p "$target/bin" "$target/lib"
  printf '#!/bin/sh\\nexport VIRTUAL_ENV=%s\\n' "$target" > "$target/bin/activate"
  printf '#!/bin/sh\\nexit 0\\n' > "$target/bin/python"
  chmod +x "$target/bin/python"
fi''',
            )
            app_dir = tmp / "app"
            rel1 = app_dir / "releases" / "rel-mirror"
            rel1.mkdir(parents=True)
            (rel1 / "requirements.txt").write_text("fastapi==0.115.0\n", encoding="utf-8")
            post_env_log = tmp / "post_env.log"
            env_base = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

            res1 = subprocess.run(
                ["bash", "-s"],
                input=venv_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "rel-mirror",
                    "PREVIOUS_RELEASE": "",
                    "SHARED_LINKS": "",
                    "ENV_FILE_PATH": "",
                    "PYTHON_BIN": sys.executable,
                    "VENV_COMMAND": "",
                    "VENV_STRATEGY": "shared-hashed",
                    "VENV_HASH_FILES": "requirements.txt",
                    "VENV_USE_UV": "true",
                    "VENV_CACHE_DIR": "",
                    "VENV_POST_INSTALL_COMMAND": f'echo "PYTHONDONTWRITEBYTECODE=${{PYTHONDONTWRITEBYTECODE:-}}" > "{post_env_log}"',
                    "INSTALL_COMMAND": (
                        "pip install --no-cache-dir -q "
                        "-i https://mirror.example.test/pypi/simple/ "
                        "--trusted-host mirror.example.test "
                        "--timeout 120 --retries 5 -r requirements.txt"
                    ),
                    "PRE_DEPLOY_SCRIPT": "",
                },
            )
            self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
            log_text = uv_log.read_text(encoding="utf-8")
            self.assertIn("uv venv --python", log_text)
            self.assertNotIn("uv venv --seed", log_text)
            self.assertIn("--compile-bytecode", log_text)
            self.assertIn("--index-url https://mirror.example.test/pypi/simple/", log_text)
            self.assertIn("--allow-insecure-host mirror.example.test", log_text)
            self.assertIn("-r requirements.txt", log_text)
            self.assertEqual(post_env_log.read_text(encoding="utf-8").strip(), "PYTHONDONTWRITEBYTECODE=1")

            # Custom non-translatable install_command should seed pip into uv venv.
            rel2 = app_dir / "releases" / "rel-custom"
            rel2.mkdir(parents=True)
            (rel2 / "requirements.txt").write_text("uvicorn==0.30.0\n", encoding="utf-8")
            uv_log.write_text("", encoding="utf-8")
            res2 = subprocess.run(
                ["bash", "-s"],
                input=venv_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "rel-custom",
                    "PREVIOUS_RELEASE": "",
                    "SHARED_LINKS": "",
                    "ENV_FILE_PATH": "",
                    "PYTHON_BIN": sys.executable,
                    "VENV_COMMAND": "",
                    "VENV_STRATEGY": "shared-hashed",
                    "VENV_HASH_FILES": "requirements.txt",
                    "VENV_USE_UV": "true",
                    "VENV_CACHE_DIR": "",
                    "VENV_POST_INSTALL_COMMAND": "",
                    "INSTALL_COMMAND": "echo custom-step && echo done",
                    "PRE_DEPLOY_SCRIPT": "",
                },
            )
            self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
            self.assertIn("uv venv --seed --python", uv_log.read_text(encoding="utf-8"))

    def test_all_v2_remote_blocks_pass_bash_syntax_check(self) -> None:
        for filename in V2_WORKFLOW_FILES:
            text = (WORKFLOWS / filename).read_text(encoding="utf-8")
            blocks = _extract_remote_blocks(text)
            self.assertGreater(len(blocks), 0, f"No REMOTE blocks found in {filename}")
            for idx, (step_name, block) in enumerate(blocks):
                with self.subTest(workflow=filename, step=f"{step_name}#{idx}"):
                    res = subprocess.run(["bash", "-n"], input=block, text=True, capture_output=True)
                    self.assertEqual(res.returncode, 0, f"{filename}:{step_name}#{idx} bash -n failed: {res.stderr}")


class V2WorkflowBehaviorTests(unittest.TestCase):
    def test_python_v2_prepare_release_detects_previous_and_rejects_non_symlink(self) -> None:
        block = _find_remote_block("reusable-deploy-python-v2.yml", "Prepare remote release directory")
        with tempfile.TemporaryDirectory(prefix="v2-py-prep-") as td:
            app_dir = Path(td) / "app"
            # Seed a valid previous release symlink.
            prev = app_dir / "releases" / "20261218T000000Z-1111111"
            prev.mkdir(parents=True)
            (app_dir / "current").symlink_to(prev)

            res = subprocess.run(
                ["bash", "-s"],
                input=block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "20261219T000000Z-2222222",
                    "BACKUP_DIR": "",
                },
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("PREVIOUS_RELEASE=20261218T000000Z-1111111", res.stdout)
            self.assertTrue((app_dir / "releases" / "20261219T000000Z-2222222").is_dir())
            self.assertTrue((app_dir / "backups").is_dir())

            # Non-symlink current directory must fail closed.
            bad_app = Path(td) / "legacy-app"
            (bad_app / "current").mkdir(parents=True)
            res_bad = subprocess.run(
                ["bash", "-s"],
                input=block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "APP_DIR": str(bad_app),
                    "RELEASE_ID": "20261219T000000Z-2222222",
                    "BACKUP_DIR": "",
                },
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("not a symlink", res_bad.stderr)

    def test_python_v2_shared_links_per_release_venv_and_path_traversal_guard(self) -> None:
        block = _find_remote_block("reusable-deploy-python-v2.yml", "Link shared paths and build per-release venv")
        with tempfile.TemporaryDirectory(prefix="v2-py-venv-") as td:
            app_dir = Path(td) / "app"
            rel_dir = app_dir / "releases" / "20261219T000000Z-abcdef0"
            (app_dir / "shared" / "data").mkdir(parents=True)
            (app_dir / "shared" / ".env").write_text("SAMPLE_KEY=ok\n", encoding="utf-8")
            rel_dir.mkdir(parents=True)
            marker = Path(td) / "pre_deploy_ran.txt"

            res = subprocess.run(
                ["bash", "-s"],
                input=block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "20261219T000000Z-abcdef0",
                    "PREVIOUS_RELEASE": "",
                    "SHARED_LINKS": ".env,data",
                    "ENV_FILE_PATH": "",
                    "PYTHON_BIN": sys.executable,
                    "VENV_COMMAND": f"mkdir -p .venv/bin && printf '#!/bin/sh\\n' > .venv/bin/activate",
                    "INSTALL_COMMAND": "echo install-ok",
                    "PRE_DEPLOY_SCRIPT": f'printf "%s" "$RELEASE_ID" > "{marker}"',
                },
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue((rel_dir / ".env").is_symlink())
            self.assertTrue((rel_dir / "data").is_symlink())
            self.assertEqual(marker.read_text(encoding="utf-8"), "20261219T000000Z-abcdef0")

            # Unsafe shared_links path must fail closed.
            res_bad = subprocess.run(
                ["bash", "-s"],
                input=block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "20261219T000000Z-abcdef0",
                    "PREVIOUS_RELEASE": "",
                    "SHARED_LINKS": "../escape",
                    "ENV_FILE_PATH": "",
                    "PYTHON_BIN": sys.executable,
                    "VENV_COMMAND": "mkdir -p .venv/bin && touch .venv/bin/activate",
                    "INSTALL_COMMAND": "",
                    "PRE_DEPLOY_SCRIPT": "",
                },
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("unsafe shared_links", res_bad.stderr)

    def test_python_v2_shared_hashed_venv_hit_miss_rollback_and_prune(self) -> None:
        venv_block = _find_remote_block("reusable-deploy-python-v2.yml", "Link shared paths and build per-release venv")
        prune_block = _find_remote_block("reusable-deploy-python-v2.yml", "Prune old releases")
        with tempfile.TemporaryDirectory(prefix="v2-py-shared-venv-") as td:
            tmp = Path(td)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_flock_shim(bin_dir)
            install_log = tmp / "install.log"
            app_dir = tmp / "app"
            env_base = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

            def run_venv(release_id: str, req_text: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                rel_dir = app_dir / "releases" / release_id
                rel_dir.mkdir(parents=True, exist_ok=True)
                if req_text:
                    (rel_dir / "requirements.txt").write_text(req_text, encoding="utf-8")
                env = {
                    **env_base,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": release_id,
                    "PREVIOUS_RELEASE": "",
                    "SHARED_LINKS": "",
                    "ENV_FILE_PATH": "",
                    "PYTHON_BIN": sys.executable,
                    "VENV_COMMAND": 'mkdir -p "$TARGET_VENV/bin" && printf "#!/bin/sh\\nexport VIRTUAL_ENV=%s\\n" "$TARGET_VENV" > "$TARGET_VENV/bin/activate"',
                    "VENV_STRATEGY": "shared-hashed",
                    "VENV_HASH_FILES": "requirements.txt",
                    "VENV_USE_UV": "false",
                    "VENV_CACHE_DIR": "",
                    "VENV_POST_INSTALL_COMMAND": "",
                    "INSTALL_COMMAND": f'echo "$RELEASE_ID:$VIRTUAL_ENV" >> "{install_log}"',
                    "PRE_DEPLOY_SCRIPT": "",
                }
                if extra_env:
                    env.update(extra_env)
                return subprocess.run(["bash", "-s"], input=venv_block, text=True, capture_output=True, env=env)

            # 1. Cache miss builds immutable shared venv and writes .ready.
            r1 = run_venv("rel-1", "fastapi==0.115.0\n")
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            self.assertIn("SHARED_VENV_STATUS=built", r1.stdout)
            h1 = re.search(r"SHARED_VENV_HASH=([0-9a-f]+)", r1.stdout)
            self.assertIsNotNone(h1)
            assert h1 is not None
            venv1 = app_dir / "shared" / "venvs" / h1.group(1)
            self.assertTrue((venv1 / ".ready").is_file())
            self.assertTrue((app_dir / "releases" / "rel-1" / ".venv").is_symlink())
            self.assertEqual((app_dir / "releases" / "rel-1" / ".venv").resolve(), venv1.resolve())
            self.assertEqual(len(install_log.read_text(encoding="utf-8").splitlines()), 1)

            # 2. Second release with identical requirements hits cache without re-running install.
            r2 = run_venv("rel-2", "fastapi==0.115.0\n")
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            self.assertIn("SHARED_VENV_STATUS=hit", r2.stdout)
            self.assertEqual((app_dir / "releases" / "rel-2" / ".venv").resolve(), venv1.resolve())
            self.assertEqual(len(install_log.read_text(encoding="utf-8").splitlines()), 1)

            # 3. Third release with updated requirements builds a new hash while preserving venv1 for rollback.
            r3 = run_venv("rel-3", "fastapi==0.116.0\n")
            self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
            self.assertIn("SHARED_VENV_STATUS=built", r3.stdout)
            h3 = re.search(r"SHARED_VENV_HASH=([0-9a-f]+)", r3.stdout)
            self.assertIsNotNone(h3)
            assert h3 is not None
            self.assertNotEqual(h1.group(1), h3.group(1))
            venv3 = app_dir / "shared" / "venvs" / h3.group(1)
            self.assertTrue((venv1 / ".ready").is_file())
            self.assertTrue((venv3 / ".ready").is_file())
            self.assertEqual(len(install_log.read_text(encoding="utf-8").splitlines()), 2)

            # 4. Failed install cleans up incomplete venv directory and leaves no .ready marker.
            r_fail = run_venv("rel-fail", "broken-pkg==9.9.9\n", {"INSTALL_COMMAND": "exit 1"})
            self.assertNotEqual(r_fail.returncode, 0)
            leftovers = [p for p in (app_dir / "shared" / "venvs").iterdir() if p.is_dir() and not p.name.startswith(".")]
            self.assertEqual(sorted(p.name for p in leftovers), sorted([h1.group(1), h3.group(1)]))

            # 5. Missing hash files safely falls back to per-release venv.
            r_fb = run_venv(
                "rel-fallback",
                "",
                {
                    "VENV_COMMAND": "mkdir -p .venv/bin && printf '#!/bin/sh\\n' > .venv/bin/activate",
                    "INSTALL_COMMAND": "echo fallback-ok",
                },
            )
            self.assertEqual(r_fb.returncode, 0, r_fb.stdout + r_fb.stderr)
            self.assertIn("falling back to per-release venv", r_fb.stderr)
            self.assertFalse((app_dir / "releases" / "rel-fallback" / ".venv").is_symlink())

            # 6. Invalid strategy fails closed.
            r_bad = run_venv("rel-bad", "fastapi==0.115.0\n", {"VENV_STRATEGY": "bogus"})
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("unsupported venv_strategy", r_bad.stderr)

            # 7. Prune removes old releases AND unreferenced (read-only) shared venvs while keeping referenced ones.
            # Set mtimes so rel-4/rel-3 are newest, rel-1/rel-2 are oldest and pruned.
            r4 = run_venv("rel-4", "fastapi==0.116.0\n")
            self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)
            for idx, name in enumerate(("rel-1", "rel-2", "rel-fail", "rel-fallback", "rel-bad", "rel-3", "rel-4"), start=1):
                p = app_dir / "releases" / name
                if p.exists():
                    os.utime(p, (idx * 1000, idx * 1000))
            (app_dir / "current").symlink_to(app_dir / "releases" / "rel-4")

            res_prune = subprocess.run(
                ["bash", "-s"],
                input=prune_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "APP_DIR": str(app_dir),
                    "KEEP_RELEASES": "2",
                    "CURRENT_RELEASE": "rel-4",
                    "PREVIOUS_RELEASE": "rel-3",
                },
            )
            self.assertEqual(res_prune.returncode, 0, res_prune.stdout + res_prune.stderr)
            self.assertFalse(venv1.exists(), "Unreferenced read-only shared venv should be pruned")
            self.assertTrue(venv3.exists(), "Referenced shared venv must be preserved")
            self.assertIn(f"Pruned unreferenced shared venv: {h1.group(1)}", res_prune.stdout)

    def test_python_v2_sqlite_wal_hot_backup_and_retention(self) -> None:
        block = _find_remote_block("reusable-deploy-python-v2.yml", "Run pre-migration backup hook")
        with tempfile.TemporaryDirectory(prefix="v2-py-sqlite-") as td:
            app_dir = Path(td) / "app"
            (app_dir / "releases" / "rel-3").mkdir(parents=True)
            backup_dir = app_dir / "backups"
            backup_dir.mkdir(parents=True)
            db_path = app_dir / "shared" / "data" / "app.db"
            db_path.parent.mkdir(parents=True)

            # Create a real WAL-mode SQLite database with active uncommitted-checkpoint data.
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT);")
            conn.execute("INSERT INTO items (name) VALUES ('wal-row-1'), ('wal-row-2');")
            conn.commit()
            try:
                # Seed 2 old backups to test retention (keep_count=2).
                for old_name in ("app-release-old1.db.gz", "app-release-old2.db.gz"):
                    p = backup_dir / old_name
                    p.write_bytes(b"old")
                os.utime(backup_dir / "app-release-old1.db.gz", (1000, 1000))
                os.utime(backup_dir / "app-release-old2.db.gz", (2000, 2000))

                res = subprocess.run(
                    ["bash", "-s"],
                    input=block,
                    text=True,
                    capture_output=True,
                    env={
                        **os.environ,
                        "APP_DIR": str(app_dir),
                        "RELEASE_ID": "rel-3",
                        "PREVIOUS_RELEASE": "rel-2",
                        "SERVICE_NAME": "sample-api.service",
                        "BACKUP_DIR": str(backup_dir),
                        "BACKUP_KEEP_COUNT": "2",
                        "SQLITE_BACKUP_DB_PATH": str(db_path),
                        "PG_BACKUP_DSN_ENV": "",
                        "BACKUP_COMMAND": "",
                        "ENV_FILE_PATH": "",
                        "PYTHON_BIN": sys.executable,
                    },
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("BACKUP_SUMMARY=SQLite 热备已完成（app-release-rel-3.db.gz）", res.stdout)

                out_gz = backup_dir / "app-release-rel-3.db.gz"
                self.assertTrue(out_gz.exists())
                self.assertEqual(stat.S_IMODE(out_gz.stat().st_mode), 0o600)

                # Decompress and verify all WAL rows were captured cleanly.
                restored_db = Path(td) / "restored.db"
                with gzip.open(out_gz, "rb") as f_in:
                    restored_db.write_bytes(f_in.read())
                with sqlite3.connect(str(restored_db)) as rconn:
                    rows = rconn.execute("SELECT name FROM items ORDER BY id;").fetchall()
                self.assertEqual(rows, [("wal-row-1",), ("wal-row-2",)])

                # Retention kept only the 2 newest archives.
                remaining = sorted(p.name for p in backup_dir.glob("app-release-*.db.gz"))
                self.assertEqual(remaining, ["app-release-old2.db.gz", "app-release-rel-3.db.gz"])
            finally:
                conn.close()

    def test_python_v2_atomic_switch_and_prune_protects_active_and_previous(self) -> None:
        switch_block = _find_remote_block("reusable-deploy-python-v2.yml", "Atomic symlink switch and service restart")
        prune_block = _find_remote_block("reusable-deploy-python-v2.yml", "Prune old releases")
        with tempfile.TemporaryDirectory(prefix="v2-py-switch-") as td:
            tmp = Path(td)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_flock_shim(bin_dir)
            svc_log = tmp / "systemctl.log"
            _write_stub(bin_dir, "systemctl", f'echo "$*" >> "{svc_log}"')

            app_dir = tmp / "app"
            for idx, name in enumerate(("rel-1", "rel-2", "rel-3", "rel-4"), start=1):
                d = app_dir / "releases" / name
                d.mkdir(parents=True)
                os.utime(d, (idx * 1000, idx * 1000))
            (app_dir / "current").symlink_to(app_dir / "releases" / "rel-1")

            lock_path = tmp / "host.lock"
            env_base = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
            res_sw = subprocess.run(
                ["bash", "-s"],
                input=switch_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "HOST_LOCK_PATH": str(lock_path),
                    "HOST_LOCK_WAIT_SECONDS": "10",
                    "HOST_LOCK_OWNER": "sample@1234567",
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "rel-4",
                    "SERVICE_NAME": "sample-api.service",
                    "EXTRA_SERVICES": "",
                    "USE_SUDO_SYSTEMCTL": "false",
                },
            )
            self.assertEqual(res_sw.returncode, 0, res_sw.stdout + res_sw.stderr)
            self.assertEqual((app_dir / "current").resolve(), (app_dir / "releases" / "rel-4").resolve())
            self.assertIn("restart sample-api.service", svc_log.read_text(encoding="utf-8"))

            # Prune with keep_releases=2, while rel-1 is previous_release: must protect rel-4, rel-3 (top 2) AND rel-1 (previous).
            res_prune = subprocess.run(
                ["bash", "-s"],
                input=prune_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "APP_DIR": str(app_dir),
                    "KEEP_RELEASES": "2",
                    "CURRENT_RELEASE": "rel-4",
                    "PREVIOUS_RELEASE": "rel-1",
                },
            )
            self.assertEqual(res_prune.returncode, 0, res_prune.stdout + res_prune.stderr)
            remaining = sorted(p.name for p in (app_dir / "releases").iterdir())
            self.assertEqual(remaining, ["rel-1", "rel-3", "rel-4"])

    def test_nextjs_v2_slot_resolution_and_upstream_nginx_guardrail(self) -> None:
        prep_block = _find_remote_block(
            "reusable-deploy-nextjs-v2.yml",
            "Prepare remote release directory and resolve target slot",
        )
        switch_block = _find_remote_block(
            "reusable-deploy-nextjs-v2.yml",
            "Switch traffic and verify (blue-green)",
            occurrence=0,
        )
        with tempfile.TemporaryDirectory(prefix="v2-next-bg-") as td:
            tmp = Path(td)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_flock_shim(bin_dir)
            nginx_log = tmp / "nginx.log"
            _write_stub(bin_dir, "systemctl", f'echo "systemctl $*" >> "{nginx_log}"')
            _write_stub(
                bin_dir,
                "nginx",
                f'echo "nginx $*" >> "{nginx_log}"; if [ "${{FAIL_NGINX_TEST:-0}}" = "1" ]; then exit 1; fi',
            )
            env_base = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

            app_dir = tmp / "web"
            # 1. First deploy picks blue.
            res1 = subprocess.run(
                ["bash", "-s"],
                input=prep_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "rel-blue",
                    "DEPLOY_STRATEGY": "blue-green",
                    "BLUE_SVC": "web-blue",
                    "GREEN_SVC": "web-green",
                    "BLUE_PORT": "3001",
                    "GREEN_PORT": "3002",
                },
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertIn("CANDIDATE_SLOT=blue", res1.stdout)
            self.assertIn("CANDIDATE_PORT=3001", res1.stdout)

            # 2. Switch to blue writes upstream config and active_slot.
            upstream_file = tmp / "upstream.conf"
            upstream_file.write_text("server 127.0.0.1:3002;\n", encoding="utf-8")
            res_sw = subprocess.run(
                ["bash", "-s"],
                input=switch_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "HOST_LOCK_PATH": str(tmp / "deploy.lock"),
                    "HOST_LOCK_WAIT_SECONDS": "10",
                    "HOST_LOCK_OWNER": "web@1234567",
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "rel-blue",
                    "ACTIVE_SLOT": "blue",
                    "ACTIVE_PORT": "3001",
                    "PREVIOUS_SLOT": "",
                    "PREVIOUS_PORT": "",
                    "UPSTREAM_CONFIG_PATH": str(upstream_file),
                    "UPSTREAM_NAME": "sample_web",
                    "RELOAD_NGINX": "true",
                    "SWITCH_COMMAND": "",
                    "EXTRA_SERVICES": "",
                    "USE_SUDO_SYSTEMCTL": "false",
                },
            )
            self.assertEqual(res_sw.returncode, 0, res_sw.stdout + res_sw.stderr)
            self.assertIn("server 127.0.0.1:3001;", upstream_file.read_text(encoding="utf-8"))
            self.assertEqual((app_dir / "active_slot").read_text(encoding="utf-8").strip(), "blue")

            # 3. Second deploy toggles from blue -> green.
            res2 = subprocess.run(
                ["bash", "-s"],
                input=prep_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "rel-green",
                    "DEPLOY_STRATEGY": "blue-green",
                    "BLUE_SVC": "web-blue",
                    "GREEN_SVC": "web-green",
                    "BLUE_PORT": "3001",
                    "GREEN_PORT": "3002",
                },
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("PREVIOUS_SLOT=blue", res2.stdout)
            self.assertIn("CANDIDATE_SLOT=green", res2.stdout)
            self.assertIn("CANDIDATE_PORT=3002", res2.stdout)

            # 4. If nginx -t fails during green switch, upstream config MUST be restored to blue!
            res_fail = subprocess.run(
                ["bash", "-s"],
                input=switch_block,
                text=True,
                capture_output=True,
                env={
                    **env_base,
                    "FAIL_NGINX_TEST": "1",
                    "HOST_LOCK_PATH": str(tmp / "deploy.lock"),
                    "HOST_LOCK_WAIT_SECONDS": "10",
                    "HOST_LOCK_OWNER": "web@7654321",
                    "APP_DIR": str(app_dir),
                    "RELEASE_ID": "rel-green",
                    "ACTIVE_SLOT": "green",
                    "ACTIVE_PORT": "3002",
                    "PREVIOUS_SLOT": "blue",
                    "PREVIOUS_PORT": "3001",
                    "UPSTREAM_CONFIG_PATH": str(upstream_file),
                    "UPSTREAM_NAME": "sample_web",
                    "RELOAD_NGINX": "true",
                    "SWITCH_COMMAND": "",
                    "EXTRA_SERVICES": "",
                    "USE_SUDO_SYSTEMCTL": "false",
                },
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("server 127.0.0.1:3001;", upstream_file.read_text(encoding="utf-8"))
            self.assertEqual((app_dir / "active_slot").read_text(encoding="utf-8").strip(), "blue")

    def test_rollback_v2_target_resolution_and_traversal_rejection(self) -> None:
        resolve_block = _find_remote_block("reusable-rollback-v2.yml", "Resolve current and target release")
        with tempfile.TemporaryDirectory(prefix="v2-rb-") as td:
            app_dir = Path(td) / "app"
            for idx, name in enumerate(("20261217T000000Z-aaaaaaa", "20261218T000000Z-bbbbbbb", "20261219T000000Z-ccccccc"), start=1):
                d = app_dir / "releases" / name
                d.mkdir(parents=True)
                os.utime(d, (idx * 1000, idx * 1000))
            (app_dir / "current").symlink_to(app_dir / "releases" / "20261219T000000Z-ccccccc")

            # Auto-select previous release when TARGET_RELEASE is empty.
            res_auto = subprocess.run(
                ["bash", "-s"],
                input=resolve_block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "APP_DIR": str(app_dir),
                    "TARGET_RELEASE": "",
                    "DEPLOY_STRATEGY": "release-symlink",
                    "BLUE_SVC": "app-blue",
                    "GREEN_SVC": "app-green",
                    "BLUE_PORT": "3001",
                    "GREEN_PORT": "3002",
                },
            )
            self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
            self.assertIn("CURRENT_RELEASE=20261219T000000Z-ccccccc", res_auto.stdout)
            self.assertIn("RESOLVED_TARGET=20261218T000000Z-bbbbbbb", res_auto.stdout)

            # Explicit older target release works.
            res_explicit = subprocess.run(
                ["bash", "-s"],
                input=resolve_block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "APP_DIR": str(app_dir),
                    "TARGET_RELEASE": "20261217T000000Z-aaaaaaa",
                    "DEPLOY_STRATEGY": "release-symlink",
                    "BLUE_SVC": "app-blue",
                    "GREEN_SVC": "app-green",
                    "BLUE_PORT": "3001",
                    "GREEN_PORT": "3002",
                },
            )
            self.assertEqual(res_explicit.returncode, 0, res_explicit.stderr)
            self.assertIn("RESOLVED_TARGET=20261217T000000Z-aaaaaaa", res_explicit.stdout)

            # Path traversal attempt must fail closed.
            res_bad = subprocess.run(
                ["bash", "-s"],
                input=resolve_block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "APP_DIR": str(app_dir),
                    "TARGET_RELEASE": "../shared",
                    "DEPLOY_STRATEGY": "release-symlink",
                    "BLUE_SVC": "app-blue",
                    "GREEN_SVC": "app-green",
                    "BLUE_PORT": "3001",
                    "GREEN_PORT": "3002",
                },
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("invalid target_release", res_bad.stderr)


    def test_v2_deploy_workflows_default_auto_tag_true_and_ignore_non_semver_tags(self) -> None:
        deploy_files = (
            "reusable-deploy-python-v2.yml",
            "reusable-deploy-nextjs-v2.yml",
        )
        for filename in deploy_files:
            text = (WORKFLOWS / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename):
                self.assertRegex(
                    text,
                    r"auto_tag:\s*\n\s*description:[^\n]+\n\s*required:\s*false\n\s*type:\s*boolean\n\s*default:\s*true",
                )
                script = _extract_step_run_block(filename, "Auto version tag")
                syntax = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
                self.assertEqual(syntax.returncode, 0, f"{filename} auto_tag bash -n failed: {syntax.stderr}")

                with tempfile.TemporaryDirectory(prefix="v2-autotag-") as td:
                    tmp = Path(td)
                    remote = tmp / "origin.git"
                    repo = tmp / "work"
                    env_file = tmp / "github_env"
                    summary_file = tmp / "github_step_summary"
                    env_file.write_text("", encoding="utf-8")
                    summary_file.write_text("", encoding="utf-8")

                    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
                    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
                    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test Bot"], check=True)
                    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
                    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
                    (repo / "README.md").write_text("hello\n", encoding="utf-8")
                    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
                    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial commit"], check=True, capture_output=True)

                    # Seed only non-semver tags: auto_tag must ignore them and start at v0.1.0.
                    for non_semver in ("vnext", "v2-backup", "v1.0.0-rc1", "backup/20260101"):
                        subprocess.run(["git", "-C", str(repo), "tag", non_semver], check=True)

                    base_env = {
                        **os.environ,
                        "GITHUB_ENV": str(env_file),
                        "GITHUB_STEP_SUMMARY": str(summary_file),
                        "TAG_PREFIX_VALUE": "v",
                    }
                    res1 = subprocess.run(
                        ["bash", "-s"],
                        input=script,
                        cwd=str(repo),
                        text=True,
                        capture_output=True,
                        env=base_env,
                    )
                    self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
                    tags1 = subprocess.check_output(
                        ["git", "--git-dir", str(remote), "tag", "-l"], text=True
                    ).splitlines()
                    self.assertIn("v0.1.0", tags1)

                    # Seed higher semver and prerelease tags; must increment strictly from v0.2.10 -> v0.2.11.
                    for tag in ("v0.2.9", "v0.2.10", "v0.2.11-beta.1", "v99-draft"):
                        subprocess.run(["git", "-C", str(repo), "tag", tag], check=True)
                    res2 = subprocess.run(
                        ["bash", "-s"],
                        input=script,
                        cwd=str(repo),
                        text=True,
                        capture_output=True,
                        env=base_env,
                    )
                    self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
                    tags2 = subprocess.check_output(
                        ["git", "--git-dir", str(remote), "tag", "-l"], text=True
                    ).splitlines()
                    self.assertIn("v0.2.11", tags2)

                    # Custom prefix with zero-padded patch must parse base-10 safely (08 -> 9).
                    subprocess.run(["git", "-C", str(repo), "tag", "rel-v1.0.08"], check=True)
                    res3 = subprocess.run(
                        ["bash", "-s"],
                        input=script,
                        cwd=str(repo),
                        text=True,
                        capture_output=True,
                        env={**base_env, "TAG_PREFIX_VALUE": "rel-v"},
                    )
                    self.assertEqual(res3.returncode, 0, res3.stdout + res3.stderr)
                    tags3 = subprocess.check_output(
                        ["git", "--git-dir", str(remote), "tag", "-l"], text=True
                    ).splitlines()
                    self.assertIn("rel-v1.0.9", tags3)


if __name__ == "__main__":
    unittest.main()
