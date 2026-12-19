from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _write_flock_shim(bin_dir: Path) -> Path:
    """Create a portable Python-backed flock shim for testing on macOS/Linux."""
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
                    if nonblock:
                        sys.exit(1)
                    if deadline is not None and time.monotonic() >= deadline:
                        sys.exit(1)
                    time.sleep(0.05)
            """
        ),
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


def _extract_remote_block(workflow_text: str, step_name: str) -> str:
    idx = workflow_text.index(f"- name: {step_name}")
    start = workflow_text.index("<<'REMOTE'\n", idx) + len("<<'REMOTE'\n")
    end = workflow_text.index("\n          REMOTE", start)
    return textwrap.dedent(workflow_text[start:end])


class HostLockWorkflowTests(unittest.TestCase):
    def test_reusable_workflows_declare_optional_host_lock_inputs(self) -> None:
        for filename in ("reusable-deploy-python.yml", "reusable-deploy-static.yml"):
            text = (WORKFLOWS / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename):
                self.assertRegex(
                    text,
                    r"host_lock_path:\s*\n\s*description:[^\n]+\n\s*required:\s*false\n\s*type:\s*string\n\s*default:\s*\"\"",
                )
                self.assertRegex(
                    text,
                    r"host_lock_wait_seconds:\s*\n\s*description:[^\n]+\n\s*required:\s*false\n\s*type:\s*number\n\s*default:\s*300",
                )

    def test_remote_lock_blocks_pass_bash_syntax_check(self) -> None:
        python_wf = (WORKFLOWS / "reusable-deploy-python.yml").read_text(encoding="utf-8")
        static_wf = (WORKFLOWS / "reusable-deploy-static.yml").read_text(encoding="utf-8")

        blocks = [
            ("python:Restart services", _extract_remote_block(python_wf, "Restart services")),
            (
                "python:Health check rollback",
                _extract_remote_block(python_wf, "Health check"),
            ),
            (
                "python:Run post-deploy script",
                _extract_remote_block(python_wf, "Run post-deploy script").replace(
                    "${{ inputs.post_deploy_script }}", ":"
                ),
            ),
            ("static:Atomic switch to live", _extract_remote_block(static_wf, "Atomic switch to live")),
            (
                "static:Restore server-managed directories",
                _extract_remote_block(static_wf, "Restore server-managed directories"),
            ),
            (
                "static:Run post-deploy script",
                _extract_remote_block(static_wf, "Run post-deploy script").replace(
                    "${{ inputs.post_deploy_script }}", ":"
                ),
            ),
        ]
        for label, block in blocks:
            with self.subTest(block=label):
                res = subprocess.run(["bash", "-n"], input=block, text=True, capture_output=True)
                self.assertEqual(res.returncode, 0, f"{label} bash -n failed: {res.stderr}")

    def test_host_lock_serializes_and_reports_holder_on_timeout(self) -> None:
        python_wf = (WORKFLOWS / "reusable-deploy-python.yml").read_text(encoding="utf-8")
        post_block = _extract_remote_block(python_wf, "Run post-deploy script")

        with tempfile.TemporaryDirectory(prefix="host-lock-test-") as td:
            tmp = Path(td)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_flock_shim(bin_dir)

            lock_file = tmp / "locks" / "deploy.lock"
            meta_file = tmp / "locks" / "deploy.meta"
            started_flag = tmp / "holder.started"
            events_log = tmp / "events.log"

            env_base = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

            # 1. Empty host_lock_path runs directly without creating lock or meta files.
            disabled_script = post_block.replace(
                "${{ inputs.post_deploy_script }}", f'echo "disabled" >> "{events_log}"'
            )
            res_disabled = subprocess.run(
                ["bash", "-s"],
                input=disabled_script,
                text=True,
                capture_output=True,
                env={**env_base, "HOST_LOCK_PATH": "", "HOST_LOCK_WAIT_SECONDS": "300"},
            )
            self.assertEqual(res_disabled.returncode, 0, res_disabled.stderr)
            self.assertFalse(lock_file.exists())
            self.assertFalse(meta_file.exists())

            # 2. Contention: holder writes .meta and sleeps; contender times out and prints holder .meta.
            holder_script = post_block.replace(
                "${{ inputs.post_deploy_script }}",
                f'touch "{started_flag}"; echo "holder-in" >> "{events_log}"; sleep 1.2; echo "holder-out" >> "{events_log}"',
            )
            holder_file = tmp / "holder.sh"
            holder_file.write_text(holder_script, encoding="utf-8")
            holder = subprocess.Popen(
                ["bash", str(holder_file)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={
                    **env_base,
                    "HOST_LOCK_PATH": str(lock_file),
                    "HOST_LOCK_WAIT_SECONDS": "5",
                    "HOST_LOCK_OWNER": "svc-a@1111111#run-1",
                },
            )
            try:
                for _ in range(50):
                    if started_flag.exists():
                        break
                    time.sleep(0.05)
                self.assertTrue(started_flag.exists(), "holder did not acquire lock")
                self.assertTrue(meta_file.exists(), "holder did not write .meta file")
                self.assertIn("owner=svc-a@1111111#run-1", meta_file.read_text(encoding="utf-8"))

                # Short timeout contender fails closed and prints holder metadata.
                timeout_script = post_block.replace(
                    "${{ inputs.post_deploy_script }}", f'echo "should-not-run" >> "{events_log}"'
                )
                res_timeout = subprocess.run(
                    ["bash", "-s"],
                    input=timeout_script,
                    text=True,
                    capture_output=True,
                    env={
                        **env_base,
                        "HOST_LOCK_PATH": str(lock_file),
                        "HOST_LOCK_WAIT_SECONDS": "0",
                        "HOST_LOCK_OWNER": "svc-b@2222222#run-2",
                    },
                )
                self.assertNotEqual(res_timeout.returncode, 0)
                self.assertIn("timed out", res_timeout.stderr)
                self.assertIn("owner=svc-a@1111111#run-1", res_timeout.stderr)

                # Queued contender waits for holder to finish, then runs after holder-out.
                queued_script = post_block.replace(
                    "${{ inputs.post_deploy_script }}",
                    f'echo "queued-in:$HOST_LOCK_HELD_PATH" >> "{events_log}"',
                )
                res_queued = subprocess.run(
                    ["bash", "-s"],
                    input=queued_script,
                    text=True,
                    capture_output=True,
                    env={
                        **env_base,
                        "HOST_LOCK_PATH": str(lock_file),
                        "HOST_LOCK_WAIT_SECONDS": "5",
                        "HOST_LOCK_OWNER": "svc-c@3333333#run-3",
                    },
                )
                holder_out, holder_err = holder.communicate(timeout=10)
                self.assertEqual(holder.returncode, 0, holder_out + holder_err)
                self.assertEqual(res_queued.returncode, 0, res_queued.stderr)
            finally:
                if holder.poll() is None:
                    holder.terminate()
                    holder.wait(timeout=5)
            self.assertFalse(meta_file.exists(), ".meta should be removed after lock release")

            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                events,
                [
                    "disabled",
                    "holder-in",
                    "holder-out",
                    f"queued-in:{lock_file}",
                ],
            )

    def test_python_rollback_preserves_exit_code_2_when_prev_missing(self) -> None:
        python_wf = (WORKFLOWS / "reusable-deploy-python.yml").read_text(encoding="utf-8")
        rollback_block = _extract_remote_block(python_wf, "Health check")

        with tempfile.TemporaryDirectory(prefix="host-lock-rb-") as td:
            tmp = Path(td)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write_flock_shim(bin_dir)

            lock_file = tmp / "deploy.lock"
            meta_file = tmp / "deploy.meta"
            res = subprocess.run(
                ["bash", "-s"],
                input=rollback_block,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                    "HOST_LOCK_PATH": str(lock_file),
                    "HOST_LOCK_WAIT_SECONDS": "5",
                    "HOST_LOCK_OWNER": "svc-rb@abcdef0#run-9",
                    "APP_DIR": str(tmp / "app"),
                    "SERVICE_NAME": "demo-svc",
                },
            )
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertFalse(meta_file.exists())


if __name__ == "__main__":
    unittest.main()
