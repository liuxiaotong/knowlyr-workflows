from __future__ import annotations

import datetime as dt
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "ci" / "check_tree_sha_dedup.py"

spec = importlib.util.spec_from_file_location("check_tree_sha_dedup", SCRIPT_PATH)
assert spec and spec.loader
dedup = importlib.util.module_from_spec(spec)
sys.modules["check_tree_sha_dedup"] = dedup
spec.loader.exec_module(dedup)


NOW = dt.datetime(2026, 12, 27, 6, 0, 0, tzinfo=dt.timezone.utc)
REPO = "example-org/sample-repo"
HEAD_SHA = "a" * 40
BEFORE_SHA = "b" * 40
PR_HEAD_SHA = "c" * 40
TREE_SHA = "d" * 40
OTHER_TREE_SHA = "e" * 40


def _iso(delta_seconds: int) -> str:
    return (NOW + dt.timedelta(seconds=delta_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_happy_routes(**overrides: Any) -> dict[str, Any]:
    routes: dict[str, Any] = {
        f"/repos/{REPO}/commits/{HEAD_SHA}": {
            "sha": HEAD_SHA,
            "commit": {"tree": {"sha": TREE_SHA}},
            "parents": [{"sha": BEFORE_SHA}],
            "files": [{"filename": "src/app.py"}],
        },
        f"/repos/{REPO}/commits/{HEAD_SHA}/pulls": [
            {
                "number": 101,
                "merged_at": _iso(-60),
                "merge_commit_sha": HEAD_SHA,
                "changed_files": 1,
                "base": {"ref": "main", "sha": BEFORE_SHA},
                "head": {"sha": PR_HEAD_SHA},
            }
        ],
        f"/repos/{REPO}/pulls/101/files?per_page=100&page=1": [
            {"filename": "src/app.py"},
        ],
        f"/repos/{REPO}/git/commits/{PR_HEAD_SHA}": {
            "sha": PR_HEAD_SHA,
            "tree": {"sha": TREE_SHA},
        },
        f"/repos/{REPO}/compare/{PR_HEAD_SHA}...{BEFORE_SHA}": {
            "status": "behind",
            "ahead_by": 0,
            "behind_by": 2,
        },
        f"/repos/{REPO}/actions/workflows/ci.yml/runs?event=pull_request&per_page=30": {
            "workflow_runs": [
                {
                    "id": 9001,
                    "event": "pull_request",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": PR_HEAD_SHA,
                    "head_commit": {"tree_id": TREE_SHA},
                    "created_at": _iso(-300),
                    "updated_at": _iso(-120),
                    "html_url": f"https://github.com/{REPO}/actions/runs/9001",
                }
            ]
        },
        f"/repos/{REPO}/actions/runs/9001/jobs?per_page=100&page=1": {
            "total_count": 2,
            "jobs": [
                {
                    "name": "unit-tests",
                    "status": "completed",
                    "conclusion": "success",
                    "steps": [{"name": "Run pytest", "conclusion": "success"}],
                },
                {
                    "name": "lint",
                    "status": "completed",
                    "conclusion": "success",
                    "steps": [{"name": "Run ruff", "conclusion": "success"}],
                },
            ],
        },
    }
    routes.update(overrides)
    return routes


def _eval_with_routes(routes: dict[str, Any], **kwargs: Any) -> dedup.DedupDecision:
    def fake_get_json(path: str) -> Any:
        if path not in routes:
            raise dedup.GitHubApiError(f"unexpected_path:{path}")
        val = routes[path]
        if isinstance(val, Exception):
            raise val
        return val

    params: dict[str, Any] = {
        "event_name": "push",
        "ref": "refs/heads/main",
        "repo": REPO,
        "sha": HEAD_SHA,
        "before_sha": BEFORE_SHA,
        "local_tree_sha": TREE_SHA,
        "workflow_file": "ci.yml",
        "allowed_refs": {"refs/heads/main", "refs/heads/master"},
        "max_age_seconds": 7200,
        "required_jobs": ["unit-tests", "lint"],
        "required_any_groups": [],
        "ignored_jobs": set(),
        "get_json": fake_get_json,
        "now": NOW,
    }
    params.update(kwargs)
    return dedup.evaluate_dedup(**params)


class TreeShaDedupTests(unittest.TestCase):
    def test_exact_match_green_pr_within_2h_skips(self) -> None:
        res = _eval_with_routes(_make_happy_routes())
        self.assertTrue(res.should_skip)
        self.assertEqual(res.reason, "matched_green_pr_same_tree")
        self.assertEqual(res.matched_pr, 101)
        self.assertEqual(res.matched_run_id, 9001)
        self.assertEqual(res.tree_sha, TREE_SHA)

    def test_protected_deploy_and_security_workflows_never_skip(self) -> None:
        protected = (
            "deploy.yml",
            ".github/workflows/deploy.yml",
            "deploy-backend.yml",
            "deploy-staging.yml",
            "rust-deploy.yml",
            "rollback-prod.yml",
            "release.yml",
            "gitleaks.yml",
            "secret-scan.yml",
            "rust-audit.yml",
            "production-verify.yml",
            "deploy-guardrails.yml",
        )
        routes = _make_happy_routes()
        for wf in protected:
            with self.subTest(workflow=wf):
                res = _eval_with_routes(routes, workflow_file=wf)
                self.assertFalse(res.should_skip)
                self.assertTrue(res.reason.startswith("protected_workflow:"))

    def test_non_push_events_never_skip(self) -> None:
        routes = _make_happy_routes()
        for ev in ("pull_request", "schedule", "workflow_dispatch", "merge_group", ""):
            with self.subTest(event=ev):
                res = _eval_with_routes(routes, event_name=ev)
                self.assertFalse(res.should_skip)
                self.assertTrue(res.reason.startswith("non_push_event:"))

    def test_non_default_ref_never_skips(self) -> None:
        res = _eval_with_routes(_make_happy_routes(), ref="refs/heads/feature/x")
        self.assertFalse(res.should_skip)
        self.assertIn("ref_not_allowed", res.reason)

    def test_direct_push_without_merged_pr_runs_full(self) -> None:
        routes = _make_happy_routes(**{f"/repos/{REPO}/commits/{HEAD_SHA}/pulls": []})
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertEqual(res.reason, "no_matching_merged_pr")

    def test_multi_commit_push_runs_full(self) -> None:
        res = _eval_with_routes(_make_happy_routes(), before_sha="f" * 40)
        self.assertFalse(res.should_skip)
        self.assertEqual(res.reason, "multi_commit_or_non_parent_before_sha")

    def test_workflow_file_changed_in_pr_runs_full(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/pulls/101/files?per_page=100&page=1": [
                    {"filename": "src/app.py"},
                    {"filename": ".github/workflows/ci.yml"},
                ],
                f"/repos/{REPO}/commits/{HEAD_SHA}/pulls": [
                    {
                        "number": 101,
                        "merged_at": _iso(-60),
                        "merge_commit_sha": HEAD_SHA,
                        "changed_files": 2,
                        "base": {"ref": "main", "sha": BEFORE_SHA},
                        "head": {"sha": PR_HEAD_SHA},
                    }
                ],
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertIn("workflow_file_changed_in_pr", res.reason)
        self.assertTrue(dedup.is_workflow_related_path(".github/workflows/ci.yml"))
        self.assertTrue(dedup.is_workflow_related_path("./.github/workflows/ci.yml"))
        self.assertTrue(dedup.is_workflow_related_path(".github/actions/setup/action.yml"))
        self.assertFalse(dedup.is_workflow_related_path("src/app.py"))

    def test_workflow_file_changed_in_commit_runs_full(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/commits/{HEAD_SHA}": {
                    "sha": HEAD_SHA,
                    "commit": {"tree": {"sha": TREE_SHA}},
                    "parents": [{"sha": BEFORE_SHA}],
                    "files": [{"filename": "scripts/ci/check_tree_sha_dedup.py"}],
                }
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertIn("workflow_file_changed_in_commit", res.reason)

    def test_tree_sha_mismatch_runs_full(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/git/commits/{PR_HEAD_SHA}": {
                    "sha": PR_HEAD_SHA,
                    "tree": {"sha": OTHER_TREE_SHA},
                }
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertEqual(res.reason, "tree_sha_mismatch")

    def test_base_ahead_of_pr_head_diverged_merge_tree_runs_full(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/compare/{PR_HEAD_SHA}...{BEFORE_SHA}": {
                    "status": "diverged",
                    "ahead_by": 1,
                    "behind_by": 2,
                }
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertIn("base_not_ancestor_of_pr_head", res.reason)

    def test_stale_pr_run_older_than_2h_runs_full(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/actions/workflows/ci.yml/runs?event=pull_request&per_page=30": {
                    "workflow_runs": [
                        {
                            "id": 9001,
                            "event": "pull_request",
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": PR_HEAD_SHA,
                            "head_commit": {"tree_id": TREE_SHA},
                            "created_at": _iso(-7500),
                            "updated_at": _iso(-7201),
                        }
                    ]
                }
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertIn("pr_run_stale", res.reason)

    def test_latest_run_failed_does_not_fallback_to_older_green_run(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/actions/workflows/ci.yml/runs?event=pull_request&per_page=30": {
                    "workflow_runs": [
                        {
                            "id": 9002,
                            "event": "pull_request",
                            "status": "completed",
                            "conclusion": "failure",
                            "head_sha": PR_HEAD_SHA,
                            "created_at": _iso(-100),
                            "updated_at": _iso(-50),
                        },
                        {
                            "id": 9001,
                            "event": "pull_request",
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": PR_HEAD_SHA,
                            "created_at": _iso(-300),
                            "updated_at": _iso(-200),
                        },
                    ]
                }
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertIn("latest_pr_run_not_success", res.reason)

    def test_required_job_skipped_in_pr_runs_full(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/actions/runs/9001/jobs?per_page=100&page=1": {
                    "total_count": 2,
                    "jobs": [
                        {
                            "name": "unit-tests",
                            "status": "completed",
                            "conclusion": "skipped",
                            "steps": [],
                        },
                        {
                            "name": "lint",
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [{"name": "Run ruff", "conclusion": "success"}],
                        },
                    ],
                }
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertEqual(res.reason, "required_job_not_succeeded:unit-tests")

    def test_required_any_jobs_accepts_self_hosted_when_cloud_skipped(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/actions/runs/9001/jobs?per_page=100&page=1": {
                    "total_count": 3,
                    "jobs": [
                        {
                            "name": "rust-ci-self-hosted",
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [{"name": "nextest", "conclusion": "success"}],
                        },
                        {
                            "name": "rust-ci-cloud",
                            "status": "completed",
                            "conclusion": "skipped",
                            "steps": [],
                        },
                        {
                            "name": "verify",
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [{"name": "gate", "conclusion": "success"}],
                        },
                    ],
                }
            }
        )
        res = _eval_with_routes(
            routes,
            required_jobs=["verify"],
            required_any_groups=[["rust-ci-self-hosted", "rust-ci-cloud"]],
        )
        self.assertTrue(res.should_skip)

    def test_api_timeout_and_errors_fail_closed(self) -> None:
        routes = _make_happy_routes(
            **{f"/repos/{REPO}/commits/{HEAD_SHA}/pulls": dedup.GitHubApiError("total_timeout_exceeded")}
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertEqual(res.reason, "api_error:total_timeout_exceeded")

    def test_truncated_pr_files_fail_closed(self) -> None:
        routes = _make_happy_routes(
            **{
                f"/repos/{REPO}/commits/{HEAD_SHA}/pulls": [
                    {
                        "number": 101,
                        "merged_at": _iso(-60),
                        "merge_commit_sha": HEAD_SHA,
                        "changed_files": 450,
                        "base": {"ref": "main", "sha": BEFORE_SHA},
                        "head": {"sha": PR_HEAD_SHA},
                    }
                ]
            }
        )
        res = _eval_with_routes(routes)
        self.assertFalse(res.should_skip)
        self.assertEqual(res.reason, "api_error:pr_files_exceeds_limit")

    def test_cli_missing_token_fails_closed_and_writes_github_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "gh_output.txt"
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("GITHUB_TOKEN", "GH_TOKEN")
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--workflow-file",
                    "ci.yml",
                    "--event-name",
                    "push",
                    "--ref",
                    "refs/heads/main",
                    "--repo",
                    REPO,
                    "--sha",
                    HEAD_SHA,
                    "--github-output",
                    str(out_file),
                ],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertIn("should_skip=false", proc.stdout)
            text = out_file.read_text(encoding="utf-8")
            self.assertIn("should_skip=false\n", text)
            self.assertIn("reason=missing_github_token\n", text)

    def test_cli_protected_workflow_fast_path_without_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "gh_output.txt"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--workflow-file",
                    "rust-deploy.yml",
                    "--event-name",
                    "push",
                    "--ref",
                    "refs/heads/main",
                    "--github-output",
                    str(out_file),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("protected_workflow:rust-deploy.yml", proc.stdout)
            self.assertIn("should_skip=false\n", out_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
