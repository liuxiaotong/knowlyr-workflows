#!/usr/bin/env python3
"""Fail-closed push:main duplicate-CI guard based on Git Tree SHA equivalence.

Skips redundant unit-test runs on default-branch push ONLY when ALL hold:
  1. Event is ``push`` on an allowed default branch (e.g. refs/heads/main).
  2. Target workflow is NOT a protected deploy/release/security workflow.
  3. Current commit matches an exact merged Pull Request (not a direct push).
  4. No workflow / action / dedup-helper files changed in the PR or commit.
  5. The PR's tested code tree (including GitHub's synthetic merge-test tree
     ``refs/pull/<N>/merge``) is mathematically identical to ``HEAD^{tree}``:
     - ``before_sha == HEAD^1`` (single-merge push, not multi-commit push),
     - ``before_sha`` is an ancestor of ``pr.head.sha`` (``ahead_by == 0``),
     - ``tree(pr.head.sha) == tree(HEAD)`` (cross-checked via local git + API).
  6. The latest completed ``pull_request`` run of the SAME workflow on
     ``pr.head.sha`` finished within ``max_age_seconds`` (default 7200s = 2h)
     with ``conclusion == "success"``, zero failed/cancelled jobs, and ALL
     required test jobs completed with ``conclusion == "success"`` (not skipped).

On ANY API failure, timeout, truncation, missing data, or ambiguity, this script
fails closed (``should_skip=false``) and exits 0 so the workflow runs full tests.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import http.client
import json
import os
import re
import ssl
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

PROTECTED_WORKFLOW_KEYWORDS = (
    "deploy",
    "release",
    "rollback",
    "publish",
    "gitleaks",
    "secret",
    "audit",
    "security",
    "production-verify",
    "guardrail",
    "canary",
)

WORKFLOW_CHANGE_PREFIXES = (
    ".github/workflows/",
    ".github/actions/",
)

WORKFLOW_CHANGE_EXACT = (
    "scripts/ci/check_tree_sha_dedup.py",
)

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_SHA = "0" * 40
BAD_JOB_CONCLUSIONS = frozenset(
    {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"}
)


@dataclasses.dataclass(frozen=True)
class DedupDecision:
    should_skip: bool
    reason: str
    matched_pr: int | None = None
    matched_run_id: int | None = None
    matched_run_url: str = ""
    tree_sha: str = ""


class GitHubApiError(RuntimeError):
    """Raised when any GitHub API call fails, times out, or returns invalid data."""


class GitHubClient:
    """Minimal stdlib-only GitHub REST client with strict per-call and total timeouts."""

    def __init__(
        self,
        *,
        api_url: str,
        token: str,
        per_request_timeout: float = 8.0,
        total_budget_seconds: float = 25.0,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.per_request_timeout = per_request_timeout
        self.deadline = time.monotonic() + total_budget_seconds

    def get_json(self, path: str) -> Any:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0.1:
            raise GitHubApiError("total_timeout_exceeded")
        timeout = min(self.per_request_timeout, remaining)
        parsed = urllib.parse.urlsplit(self.api_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        if not host:
            raise GitHubApiError("invalid_api_url")
        base_path = parsed.path.rstrip("/")
        req_path = f"{base_path}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "knowlyr-ci-tree-sha-dedup/1",
        }
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                port=parsed.port or 443,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
        elif scheme == "http" and host in ("127.0.0.1", "localhost"):
            conn = http.client.HTTPConnection(
                host,
                port=parsed.port or 80,
                timeout=timeout,
            )
        else:
            raise GitHubApiError(f"unsupported_api_scheme:{scheme}")
        try:
            conn.request("GET", req_path, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            if resp.status != 200:
                raise GitHubApiError(f"http_error_{resp.status}")
        except GitHubApiError:
            raise
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            raise GitHubApiError(f"network_error:{type(exc).__name__}") from exc
        finally:
            conn.close()
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GitHubApiError("invalid_json") from exc


def is_protected_workflow(workflow_file: str) -> bool:
    """Return True if workflow_file matches any deploy/release/security pattern."""
    normalized = workflow_file.strip().replace("\\", "/").lower()
    if not normalized:
        return True
    basename = normalized.rsplit("/", 1)[-1]
    return any(kw in basename or kw in normalized for kw in PROTECTED_WORKFLOW_KEYWORDS)


def is_workflow_related_path(file_path: str) -> bool:
    """Return True if a changed file modifies CI workflows, actions, or this helper."""
    norm = file_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if norm in WORKFLOW_CHANGE_EXACT:
        return True
    return any(norm.startswith(prefix) for prefix in WORKFLOW_CHANGE_PREFIXES)


def parse_iso8601(ts: str) -> dt.datetime:
    if not ts or not isinstance(ts, str):
        raise ValueError("empty timestamp")
    value = ts.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def resolve_local_tree_sha(ref: str = "HEAD") -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", f"{ref}^{{tree}}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
    except (subprocess.SubprocessError, OSError):
        return ""
    return out if HEX40_RE.match(out) else ""


def _parse_job_specs(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _parse_any_job_groups(raw: str) -> list[list[str]]:
    groups: list[list[str]] = []
    for group_raw in raw.split(","):
        group_raw = group_raw.strip()
        if not group_raw:
            continue
        members = [m.strip() for m in group_raw.split("|") if m.strip()]
        if members:
            groups.append(members)
    return groups


def _fetch_pr_files(
    get_json: Callable[[str], Any],
    repo: str,
    pr_number: int,
    expected_count: int | None,
) -> list[dict[str, Any]]:
    if expected_count is not None and expected_count > 300:
        raise GitHubApiError("pr_files_exceeds_limit")
    files: list[dict[str, Any]] = []
    for page in range(1, 4):
        batch = get_json(f"/repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}")
        if not isinstance(batch, list):
            raise GitHubApiError("invalid_pr_files_payload")
        files.extend(batch)
        if len(batch) < 100:
            break
    if expected_count is not None and len(files) < expected_count:
        raise GitHubApiError("pr_files_truncated")
    return files


def _fetch_run_jobs(
    get_json: Callable[[str], Any],
    repo: str,
    run_id: int,
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    total_count: int | None = None
    for page in range(1, 6):
        payload = get_json(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&page={page}")
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise GitHubApiError("invalid_jobs_payload")
        if total_count is None:
            raw_total = payload.get("total_count")
            if isinstance(raw_total, int):
                total_count = raw_total
        batch = payload["jobs"]
        jobs.extend(batch)
        if len(batch) < 100:
            break
    if total_count is not None and len(jobs) < total_count:
        raise GitHubApiError("jobs_list_truncated")
    return jobs


def _job_has_successful_step(job: dict[str, Any]) -> bool:
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps:
        # Some reusable-workflow wrapper jobs omit steps; allow only when job itself succeeded.
        return job.get("conclusion") == "success"
    return any(
        isinstance(step, dict) and step.get("conclusion") == "success"
        for step in steps
    )


def _validate_run_jobs(
    jobs: list[dict[str, Any]],
    *,
    required_jobs: list[str],
    required_any_groups: list[list[str]],
    ignored_jobs: set[str],
) -> tuple[bool, str]:
    if not jobs:
        return False, "pr_run_has_no_jobs"

    by_name: dict[str, list[dict[str, Any]]] = {}
    succeeded_non_ignored = 0

    for job in jobs:
        if not isinstance(job, dict):
            return False, "invalid_job_entry"
        name = str(job.get("name") or "").strip()
        status = str(job.get("status") or "").strip()
        conclusion = job.get("conclusion")
        if name in ignored_jobs:
            continue
        if status != "completed":
            return False, f"pr_job_incomplete:{name}"
        if conclusion in BAD_JOB_CONCLUSIONS or conclusion is None:
            return False, f"pr_job_failed:{name}:{conclusion}"
        by_name.setdefault(name, []).append(job)
        if conclusion == "success":
            succeeded_non_ignored += 1

    if succeeded_non_ignored == 0:
        return False, "pr_run_zero_succeeded_jobs"

    if required_jobs:
        for req in required_jobs:
            matched = by_name.get(req, [])
            if not matched:
                return False, f"missing_required_job:{req}"
            if not any(
                j.get("conclusion") == "success" and _job_has_successful_step(j)
                for j in matched
            ):
                return False, f"required_job_not_succeeded:{req}"
    else:
        # Without an explicit required_jobs list, refuse to skip if ANY non-ignored job was skipped.
        for name, entries in by_name.items():
            if not any(
                j.get("conclusion") == "success" and _job_has_successful_step(j)
                for j in entries
            ):
                return False, f"unlisted_job_not_succeeded:{name}"

    for group in required_any_groups:
        ok = False
        for candidate in group:
            entries = by_name.get(candidate, [])
            if any(
                j.get("conclusion") == "success" and _job_has_successful_step(j)
                for j in entries
            ):
                ok = True
                break
        if not ok:
            return False, f"missing_required_any_job:{'|'.join(group)}"

    return True, "ok"


def evaluate_dedup(
    *,
    event_name: str,
    ref: str,
    repo: str,
    sha: str,
    before_sha: str,
    local_tree_sha: str,
    workflow_file: str,
    allowed_refs: set[str],
    max_age_seconds: int,
    required_jobs: list[str],
    required_any_groups: list[list[str]],
    ignored_jobs: set[str],
    get_json: Callable[[str], Any],
    now: dt.datetime | None = None,
) -> DedupDecision:
    """Pure fail-closed evaluation engine (unit-testable with mocked get_json)."""
    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)

    # 1. Event & ref guards
    if event_name != "push":
        return DedupDecision(False, f"non_push_event:{event_name or 'empty'}")

    if ref not in allowed_refs:
        return DedupDecision(False, f"ref_not_allowed:{ref or 'empty'}")

    branch_name = ref.removeprefix("refs/heads/")
    if not branch_name or branch_name == ref:
        return DedupDecision(False, f"non_branch_ref:{ref}")

    # 2. Hard-coded protected workflow guard (NEVER skip deploy / release / security)
    workflow_basename = workflow_file.strip().replace("\\", "/").rsplit("/", 1)[-1]
    if is_protected_workflow(workflow_file):
        return DedupDecision(False, f"protected_workflow:{workflow_file}")

    # 3. Validate SHAs & inputs
    if not repo or "/" not in repo:
        return DedupDecision(False, "invalid_repo")
    if not HEX40_RE.match(sha):
        return DedupDecision(False, "invalid_head_sha")
    if not HEX40_RE.match(local_tree_sha):
        return DedupDecision(False, "missing_local_tree_sha")
    if before_sha and before_sha == ZERO_SHA:
        return DedupDecision(False, "branch_creation_push")
    if before_sha and not HEX40_RE.match(before_sha):
        return DedupDecision(False, "invalid_before_sha")

    try:
        # 4. Cross-check current commit tree & parent via GitHub API
        commit_obj = get_json(f"/repos/{repo}/commits/{sha}")
        if not isinstance(commit_obj, dict):
            return DedupDecision(False, "invalid_commit_payload")

        api_tree_sha = str(
            (commit_obj.get("commit") or {}).get("tree", {}).get("sha") or ""
        )
        if not HEX40_RE.match(api_tree_sha):
            return DedupDecision(False, "missing_api_tree_sha")
        if api_tree_sha != local_tree_sha:
            return DedupDecision(False, "tree_mismatch_local_vs_api")

        parents = commit_obj.get("parents")
        if not isinstance(parents, list) or not parents:
            return DedupDecision(False, "commit_has_no_parent")
        parent_sha = str(parents[0].get("sha") or "")
        if not HEX40_RE.match(parent_sha):
            return DedupDecision(False, "invalid_parent_sha")
        if before_sha and before_sha != parent_sha:
            # Multi-commit push or history rewrite -> never skip.
            return DedupDecision(False, "multi_commit_or_non_parent_before_sha")
        effective_before_sha = before_sha or parent_sha

        # 5. Reject if current commit itself modified workflow/action files or file list is truncated
        commit_files = commit_obj.get("files")
        if not isinstance(commit_files, list) or len(commit_files) >= 300:
            return DedupDecision(False, "commit_files_missing_or_truncated")
        for fobj in commit_files:
            fname = str((fobj or {}).get("filename") or "")
            if is_workflow_related_path(fname):
                return DedupDecision(False, f"workflow_file_changed_in_commit:{fname}")

        # 6. Identify the exact merged PR (rejects direct pushes to main)
        pulls = get_json(f"/repos/{repo}/commits/{sha}/pulls")
        if not isinstance(pulls, list):
            return DedupDecision(False, "invalid_pulls_payload")
        matched_prs = [
            pr
            for pr in pulls
            if isinstance(pr, dict)
            and pr.get("merged_at")
            and pr.get("merge_commit_sha") == sha
            and (pr.get("base") or {}).get("ref") == branch_name
        ]
        if len(matched_prs) == 0:
            return DedupDecision(False, "no_matching_merged_pr")
        if len(matched_prs) > 1:
            return DedupDecision(False, "ambiguous_merged_prs")
        pr = matched_prs[0]

        pr_number = pr.get("number")
        pr_head_sha = str((pr.get("head") or {}).get("sha") or "")
        if not isinstance(pr_number, int) or not HEX40_RE.match(pr_head_sha):
            return DedupDecision(False, "invalid_pr_metadata")

        # 7. Reject if PR changed any workflow / action / dedup file
        pr_changed_count = pr.get("changed_files")
        expected_pr_files = pr_changed_count if isinstance(pr_changed_count, int) else None
        pr_files = _fetch_pr_files(get_json, repo, pr_number, expected_pr_files)
        for fobj in pr_files:
            fname = str((fobj or {}).get("filename") or "")
            if is_workflow_related_path(fname):
                return DedupDecision(False, f"workflow_file_changed_in_pr:{fname}")

        # 8. Mathematical proof that PR tested the exact same tree (including refs/pull/N/merge)
        pr_head_git = get_json(f"/repos/{repo}/git/commits/{pr_head_sha}")
        if not isinstance(pr_head_git, dict):
            return DedupDecision(False, "invalid_pr_head_commit")
        pr_head_tree = str((pr_head_git.get("tree") or {}).get("sha") or "")
        if not HEX40_RE.match(pr_head_tree):
            return DedupDecision(False, "missing_pr_head_tree")
        if pr_head_tree != local_tree_sha:
            return DedupDecision(False, "tree_sha_mismatch")

        # Verify effective_before_sha (main immediately before merge) is an ancestor of pr_head_sha.
        # When ahead_by == 0 and status in ("identical", "behind"), pr_head_sha already contains
        # all of main up to effective_before_sha, so GitHub's synthetic merge-test tree
        # refs/pull/<N>/merge during PR CI was guaranteed identical to pr_head_tree == local_tree_sha.
        cmp_obj = get_json(f"/repos/{repo}/compare/{pr_head_sha}...{effective_before_sha}")
        if not isinstance(cmp_obj, dict):
            return DedupDecision(False, "invalid_compare_payload")
        cmp_status = str(cmp_obj.get("status") or "")
        ahead_by = cmp_obj.get("ahead_by")
        if cmp_status not in ("identical", "behind") or ahead_by != 0:
            return DedupDecision(
                False,
                f"base_not_ancestor_of_pr_head:status={cmp_status},ahead_by={ahead_by}",
            )

        # 9. Find latest completed pull_request run of the SAME workflow on pr_head_sha
        wf_encoded = urllib.parse.quote(workflow_basename, safe="")
        runs_payload = get_json(
            f"/repos/{repo}/actions/workflows/{wf_encoded}/runs?event=pull_request&per_page=30"
        )
        if not isinstance(runs_payload, dict) or not isinstance(runs_payload.get("workflow_runs"), list):
            return DedupDecision(False, "invalid_workflow_runs_payload")

        matching_runs = [
            r
            for r in runs_payload["workflow_runs"]
            if isinstance(r, dict)
            and r.get("event") == "pull_request"
            and r.get("head_sha") == pr_head_sha
        ]
        if not matching_runs:
            return DedupDecision(False, "no_matching_pr_workflow_run")

        # Sort newest first by created_at (fallback id) and inspect the latest run strictly.
        # If the latest run on pr_head_sha failed or is still in progress, NEVER fall back
        # to an older green run!
        matching_runs.sort(
            key=lambda r: (str(r.get("created_at") or ""), int(r.get("id") or 0)),
            reverse=True,
        )
        latest = matching_runs[0]
        run_id = latest.get("id")
        if not isinstance(run_id, int):
            return DedupDecision(False, "invalid_run_id")
        if latest.get("status") != "completed":
            return DedupDecision(False, f"latest_pr_run_not_completed:{latest.get('status')}")
        if latest.get("conclusion") != "success":
            return DedupDecision(False, f"latest_pr_run_not_success:{latest.get('conclusion')}")

        run_tree_id = str((latest.get("head_commit") or {}).get("tree_id") or "")
        if run_tree_id and run_tree_id != local_tree_sha:
            return DedupDecision(False, "run_head_commit_tree_mismatch")

        # Check 2-hour freshness window against completed/updated timestamp
        updated_at_raw = str(latest.get("updated_at") or "")
        created_at_raw = str(latest.get("created_at") or "")
        try:
            updated_at = parse_iso8601(updated_at_raw)
            created_at = parse_iso8601(created_at_raw)
        except ValueError:
            return DedupDecision(False, "invalid_run_timestamps")

        age_seconds = (now_utc - updated_at).total_seconds()
        if age_seconds > max_age_seconds:
            return DedupDecision(False, f"pr_run_stale:{int(age_seconds)}s>{max_age_seconds}s")
        if age_seconds < -300:
            return DedupDecision(False, "pr_run_future_timestamp")
        if (now_utc - created_at).total_seconds() > max_age_seconds + 3600:
            return DedupDecision(False, "pr_run_created_too_old")

        # 10. Confirm PR run actually executed full required tests and passed
        jobs = _fetch_run_jobs(get_json, repo, run_id)
        ok, job_reason = _validate_run_jobs(
            jobs,
            required_jobs=required_jobs,
            required_any_groups=required_any_groups,
            ignored_jobs=ignored_jobs,
        )
        if not ok:
            return DedupDecision(False, job_reason)

        return DedupDecision(
            should_skip=True,
            reason="matched_green_pr_same_tree",
            matched_pr=pr_number,
            matched_run_id=run_id,
            matched_run_url=str(latest.get("html_url") or ""),
            tree_sha=local_tree_sha,
        )
    except GitHubApiError as exc:
        return DedupDecision(False, f"api_error:{exc}")
    except Exception as exc:  # noqa: BLE001 — fail-closed guarantee
        return DedupDecision(False, f"unexpected_error:{type(exc).__name__}")


def write_github_outputs(decision: DedupDecision, output_path: str | None) -> None:
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as fh:
        fh.write(f"should_skip={'true' if decision.should_skip else 'false'}\n")
        fh.write(f"reason={decision.reason}\n")
        fh.write(f"matched_pr={decision.matched_pr or ''}\n")
        fh.write(f"matched_run_id={decision.matched_run_id or ''}\n")
        fh.write(f"matched_run_url={decision.matched_run_url}\n")
        fh.write(f"tree_sha={decision.tree_sha}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed push:main duplicate-CI guard using Git Tree SHA equivalence."
    )
    parser.add_argument("--workflow-file", required=True, help="Workflow filename (e.g. test.yml)")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--before-sha", default=os.environ.get("GITHUB_EVENT_BEFORE", ""))
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    parser.add_argument("--tree-sha", default="", help="Override git rev-parse HEAD^{tree}")
    parser.add_argument(
        "--allowed-refs",
        default="refs/heads/main,refs/heads/master",
        help="Comma-separated refs eligible for dedup",
    )
    parser.add_argument("--max-age-seconds", type=int, default=7200)
    parser.add_argument(
        "--required-jobs",
        default="",
        help="Comma-separated job names that MUST have conclusion=success in the matched PR run",
    )
    parser.add_argument(
        "--required-any-jobs",
        default="",
        help="Comma-separated groups of pipe-separated job names (e.g. 'ci-self-hosted|ci-cloud')",
    )
    parser.add_argument(
        "--ignore-jobs",
        default="",
        help="Comma-separated non-blocking job names to ignore during validation",
    )
    parser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    parser.add_argument("--per-request-timeout", type=float, default=8.0)
    parser.add_argument("--total-timeout", type=float, default=25.0)
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    args = parser.parse_args(argv)

    # Fast-path before needing a token or git tree on non-push events / protected workflows
    if args.event_name != "push":
        decision = DedupDecision(False, f"non_push_event:{args.event_name or 'empty'}")
    elif is_protected_workflow(args.workflow_file):
        decision = DedupDecision(False, f"protected_workflow:{args.workflow_file}")
    else:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        if not token:
            decision = DedupDecision(False, "missing_github_token")
        else:
            tree_sha = args.tree_sha.strip() or resolve_local_tree_sha("HEAD")
            client = GitHubClient(
                api_url=args.api_url,
                token=token,
                per_request_timeout=args.per_request_timeout,
                total_budget_seconds=args.total_timeout,
            )
            decision = evaluate_dedup(
                event_name=args.event_name,
                ref=args.ref,
                repo=args.repo,
                sha=args.sha,
                before_sha=args.before_sha.strip(),
                local_tree_sha=tree_sha,
                workflow_file=args.workflow_file,
                allowed_refs={r.strip() for r in args.allowed_refs.split(",") if r.strip()},
                max_age_seconds=args.max_age_seconds,
                required_jobs=_parse_job_specs(args.required_jobs),
                required_any_groups=_parse_any_job_groups(args.required_any_jobs),
                ignored_jobs=set(_parse_job_specs(args.ignore_jobs)),
                get_json=client.get_json,
            )

    write_github_outputs(decision, args.github_output or None)
    summary = (
        f"[tree-sha-dedup] should_skip={str(decision.should_skip).lower()} "
        f"reason={decision.reason}"
    )
    if decision.should_skip:
        summary += (
            f" pr=#{decision.matched_pr} run_id={decision.matched_run_id} "
            f"tree={decision.tree_sha[:12]} url={decision.matched_run_url}"
        )
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
