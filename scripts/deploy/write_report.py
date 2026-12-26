#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PHASE_LABELS = {
    "setup_ssh": "配置 SSH 连接",
    "prepare_release": "准备版本目录",
    "backup": "执行发布前备份",
    "sync_release": "同步版本产物",
    "install_dependencies": "安装依赖",
    "install_build_dependencies": "安装构建依赖",
    "build": "构建",
    "build_site": "构建站点",
    "prepare_bundle": "打包产物",
    "snapshot": "创建回滚快照",
    "stop_service": "停止旧服务",
    "pre_deploy_script": "执行发布前脚本",
    "deploy_code": "同步代码",
    "deploy_staging": "发布到预发布目录",
    "write_server_env": "写入服务器环境变量",
    "start_candidate": "启动新槽位实例",
    "switch_traffic": "切换流量与软链",
    "restart_services": "重启服务",
    "run_migrations": "执行数据库迁移",
    "post_deploy_script": "执行发布后脚本",
    "health_check": "上线后检查",
    "public_health_check": "公网外部验活",
    "verify_build": "构建校验",
    "staging_health_check": "预发布校验",
    "atomic_switch": "原子切换",
    "restore_server_dirs": "恢复服务器托管目录",
    "cleanup": "清理备份",
    "cleanup_releases": "清理历史版本",
    "rollback_switch": "回切目标版本",
    "rollback_verify": "回滚后验活",
    "auto_tag": "生成版本标签",
    "completed": "完成",
}

MAX_RELEASE_NOTE_CHARS = 120
MAX_RELEASE_DIFF_CHARS = 12000
MAX_ERROR_EXCERPT_CHARS = 800
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate deploy receipt artifacts.")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--status", required=True, choices=("success", "failure"))
    parser.add_argument("--subject", default="")
    parser.add_argument("--public-url", default="")
    parser.add_argument("--health-url", default="")
    parser.add_argument("--service-name", default="")
    parser.add_argument("--target-path", default="")
    parser.add_argument("--phase", default="")
    parser.add_argument("--rollback-attempted", default="false")
    parser.add_argument("--rollback-result", default="")
    parser.add_argument("--smoke-file", default="")
    parser.add_argument("--legacy-receipt", default="")
    parser.add_argument("--environment", default="")
    parser.add_argument("--action", default="", choices=("", "deploy", "rollback"))
    parser.add_argument("--actor", default="")
    parser.add_argument("--pr-number", default="")
    parser.add_argument("--pr-url", default="")
    parser.add_argument("--pr-title", default="")
    parser.add_argument("--started-at", default="")
    parser.add_argument("--duration-seconds", default="")
    parser.add_argument("--deploy-mode", default="")
    parser.add_argument("--release-id", default="")
    parser.add_argument("--previous-release", default="")
    parser.add_argument("--backup-summary", default="")
    parser.add_argument("--rollback-command", default="")
    parser.add_argument("--rollback-url", default="")
    parser.add_argument("--error-excerpt", default="")
    parser.add_argument("--error-excerpt-file", default="")
    return parser.parse_args()


def to_bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def load_json(path: str) -> dict[str, Any]:
    if not path:
        return {}
    candidate = Path(path)
    if not candidate.exists():
        return {}
    return json.loads(candidate.read_text(encoding="utf-8"))


def phase_label(phase: str) -> str:
    return PHASE_LABELS.get(phase, phase or "未知阶段")


def smoke_summary(smoke: dict[str, Any], status: str, phase: str) -> str:
    if smoke.get("summary"):
        return str(smoke["summary"])
    if smoke.get("status") == "success":
        return "上线后检查通过"
    if smoke.get("status") == "failure":
        return "上线后检查失败"
    if status == "failure":
        return f"未完成，当前卡在“{phase_label(phase)}”"
    return "已完成，但未写入详细上线后检查摘要"


def rollback_summary(attempted: bool, result: str) -> str:
    if not attempted:
        if result == "available_if_needed":
            return "未触发，回滚路径仍可用"
        return "未触发"
    mapping = {
        "success": "已成功",
        "failed": "尝试了，但失败",
        "not_available": "尝试了，但缺少可用回滚快照",
        "partial": "已触发，结果需要人工复核",
    }
    return mapping.get(result, result or "已触发，结果待确认")


def repo_name(full_name: str) -> str:
    if "/" in full_name:
        return full_name.split("/", 1)[1]
    return full_name


def git_output(args: list[str]) -> str:
    try:
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return ""


def clean_subject(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw).strip()
    text = re.sub(
        r"^(feat|fix|docs|refactor|perf|test|chore|ci|build|style|revert)(\([^)]+\))?!?:\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    if re.match(r"^Merge pull request #\d+ from .+$", text, flags=re.IGNORECASE):
        return ""
    if re.match(r"^Merge branch .+$", text, flags=re.IGNORECASE):
        return ""
    return text.strip("。.;； ")


def clean_release_note(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw).strip()
    text = re.sub(
        r"^(release[-_ ]?note|upgrade[-_ ]?note|升级说明|变更说明|版本变化)\s*[:：]\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = text.strip(" -•*。.;；'\"")
    if len(text) > MAX_RELEASE_NOTE_CHARS:
        text = text[: MAX_RELEASE_NOTE_CHARS - 3].rstrip(" ，,。.;；") + "..."
    return text


def weak_release_note(text: str) -> bool:
    lower = text.lower().strip(" 。.;；")
    weak = {
        "本次提交已上线",
        "本次更新已上线",
        "更新了一些内容",
        "修复若干问题",
        "优化若干体验",
        "update",
        "updates",
        "misc",
    }
    return not text or lower in weak or len(text) < 8


def release_range() -> str:
    before = os.getenv("GITHUB_EVENT_BEFORE", "").strip()
    sha = os.getenv("GITHUB_SHA", "").strip()

    event_path = os.getenv("GITHUB_EVENT_PATH", "").strip()
    if not before and event_path and Path(event_path).exists():
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
            before = str(event.get("before") or "").strip()
        except Exception:
            before = ""

    if before and not re.fullmatch(r"0+", before) and sha:
        return f"{before}..{sha}"
    if sha:
        parent = git_output(["rev-parse", f"{sha}^"]).strip()
        if parent:
            return f"{parent}..{sha}"
    return "HEAD~1..HEAD"


def release_notes_from_bodies(range_expr: str) -> list[str]:
    bodies = git_output(["log", "--format=%B%x1e", range_expr]).split("\x1e")
    notes: list[str] = []
    seen: set[str] = set()
    for body in bodies:
        for line in body.splitlines():
            match = re.match(
                r"^(?:release[-_ ]?note|upgrade[-_ ]?note|升级说明|变更说明)\s*[:：]\s*(.+)$",
                line.strip(),
                flags=re.IGNORECASE,
            )
            if not match:
                continue
            item = clean_release_note(match.group(1))
            if not item:
                continue
            key = item.lower()
            if key in seen:
                continue
            seen.add(key)
            notes.append(item)
    return notes


def fallback_note_from_subjects(range_expr: str) -> str:
    subjects = git_output(["log", "--format=%s", range_expr]).splitlines()
    if not subjects:
        subjects = git_output(["log", "--format=%s", "-n", "5", os.getenv("GITHUB_SHA") or "HEAD"]).splitlines()
    cleaned: list[str] = []
    seen: set[str] = set()
    for subject in subjects:
        item = clean_subject(subject)
        lower = item.lower()
        if not item or lower.startswith("merge ") or lower in {"update", "updates", "misc", "wip"}:
            continue
        if lower in seen:
            continue
        seen.add(lower)
        cleaned.append(item)
    return clean_release_note("；".join(cleaned[:3])) if cleaned else "本次提交已上线"


def release_context(range_expr: str) -> str:
    commits = git_output(["log", "--format=%h %s", range_expr]).strip()
    names = git_output(["diff", "--name-status", range_expr]).strip()
    stat = git_output(["diff", "--stat", range_expr]).strip()
    diff = git_output(["diff", "--unified=1", "--no-ext-diff", range_expr]).strip()
    if len(diff) > MAX_RELEASE_DIFF_CHARS:
        diff = diff[:MAX_RELEASE_DIFF_CHARS] + "\n...[diff truncated]"
    return "\n\n".join(
        [
            "Commits:\n" + (commits or "(none)"),
            "Changed files:\n" + (names or "(none)"),
            "Diff stat:\n" + (stat or "(none)"),
            "Diff:\n" + (diff or "(none)"),
        ]
    )


def resolve_llm_base_url() -> str:
    raw = (
        os.getenv("RELEASE_NOTE_LLM_BASE_URL", "").strip()
        or os.getenv("RELEASE_NOTE_LLM_DEFAULT_BASE_URL", "").strip()
        or os.getenv("OPENAI_BASE_URL", "").strip()
        or os.getenv("LLM_PROXY_BASE_URL", "").strip()
    ).rstrip("/")
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return raw


def llm_release_note(context: str, subject: str) -> str:
    api_key = (
        os.getenv("RELEASE_NOTE_LLM_API_KEY", "").strip()
        or os.getenv("SENTINEL_CODEX_API_KEY", "").strip()
        or os.getenv("SENTINEL_SILT_OPENAI_KEY", "").strip()
        or os.getenv("OPENAI_API_KEY", "").strip()
        or os.getenv("LLM_PROXY_API_KEY", "").strip()
    )
    if not api_key:
        return ""
    base_url = resolve_llm_base_url()
    if not base_url:
        print("LLM release note skipped: RELEASE_NOTE_LLM_BASE_URL is empty or invalid")
        return ""
    model = os.getenv("RELEASE_NOTE_LLM_MODEL", "gpt-6.3-astra").strip() or "gpt-6.3-astra"
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是发布经理。根据代码 diff 判断本次版本变化，写一句中文升级说明。"
                    "要求：只输出一句；40-90 字；不要自称；不要写“AI”；不要写空泛词；"
                    "不要说部署成功、健康检查、commit；必须说清这个版本具体实现或改变了什么。"
                ),
            },
            {"role": "user", "content": f"项目：{subject or '当前项目'}\n请生成通知里的“升级说明”。\n\n{context}"},
        ],
        "max_tokens": 120,
    }
    try:
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (ValueError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, Exception) as exc:  # noqa: BLE001
        print(f"LLM release note skipped: {exc}")
        return ""
    choices = result.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    return clean_release_note(str(message.get("content") or choices[0].get("text") or ""))


def build_release_note(subject: str) -> tuple[str, str]:
    manual = (
        os.getenv("DEPLOY_RELEASE_NOTE", "").strip()
        or os.getenv("RELEASE_NOTE", "").strip()
        or os.getenv("MANUAL_RELEASE_NOTE", "").strip()
    )
    if manual:
        return clean_release_note(manual), "manual"

    range_expr = release_range()
    note = llm_release_note(release_context(range_expr), subject)
    if not weak_release_note(note):
        return note, "llm"

    explicit_notes = release_notes_from_bodies(range_expr)
    if explicit_notes:
        note = clean_release_note("；".join(explicit_notes[:3]))
        if not weak_release_note(note):
            return note, "commit_body"

    note = fallback_note_from_subjects(range_expr)
    if not weak_release_note(note):
        return note, "commit_subject"

    return "本次提交已上线", "fallback"


def normalize_environment(raw: str) -> tuple[str, str]:
    value = raw.strip()
    if not value:
        return "", ""
    lower = value.lower()
    mapping = {
        "prod": ("production", "PROD"),
        "production": ("production", "PROD"),
        "staging": ("staging", "STAGING"),
        "stage": ("staging", "STAGING"),
        "preprod": ("staging", "STAGING"),
        "dev": ("development", "DEV"),
        "development": ("development", "DEV"),
        "preview": ("preview", "PREVIEW"),
    }
    return mapping.get(lower, (lower, value.upper()))


def parse_started_at(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    try:
        epoch = float(text)
        return datetime.fromtimestamp(epoch, tz=timezone.utc)
    except ValueError:
        pass
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def compute_duration_seconds(duration_raw: str, started_at_raw: str, now: datetime) -> int | None:
    text = duration_raw.strip()
    if text:
        try:
            return max(0, int(round(float(text))))
        except ValueError:
            pass
    started = parse_started_at(started_at_raw)
    if started is not None:
        return max(0, int(round((now - started).total_seconds())))
    return None


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return ""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, rem_secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {rem_secs}s" if rem_secs else f"{minutes}m"
    hours, rem_mins = divmod(minutes, 60)
    parts = [f"{hours}h"]
    if rem_mins:
        parts.append(f"{rem_mins}m")
    if rem_secs:
        parts.append(f"{rem_secs}s")
    return " ".join(parts)


def detect_commit_subject(github_sha: str) -> str:
    if not github_sha:
        return ""
    return git_output(["log", "-1", "--format=%s", github_sha]).strip()


def detect_pr_metadata(
    *,
    explicit_number: str,
    explicit_url: str,
    explicit_title: str,
    commit_subject: str,
    github_repository: str,
    server_url: str,
) -> tuple[str, str, str]:
    pr_number = explicit_number.strip().lstrip("#")
    pr_url = explicit_url.strip()
    pr_title = explicit_title.strip()

    event_path = os.getenv("GITHUB_EVENT_PATH", "").strip()
    if event_path and Path(event_path).exists():
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except Exception:
            event = {}
        pr_obj = event.get("pull_request")
        if isinstance(pr_obj, dict):
            if not pr_number and pr_obj.get("number") is not None:
                pr_number = str(pr_obj["number"]).strip()
            if not pr_url and pr_obj.get("html_url"):
                pr_url = str(pr_obj["html_url"]).strip()
            if not pr_title and pr_obj.get("title"):
                pr_title = str(pr_obj["title"]).strip()

    if not pr_number and commit_subject:
        match = re.search(r"\(#(\d+)\)\s*$", commit_subject) or re.search(
            r"Merge pull request #(\d+)\b", commit_subject, flags=re.IGNORECASE
        )
        if match:
            pr_number = match.group(1)

    if pr_number and not pr_url and github_repository:
        pr_url = f"{server_url.rstrip('/')}/{github_repository}/pull/{pr_number}"

    return pr_number, pr_url, pr_title


def load_error_excerpt(explicit_excerpt: str, excerpt_file: str) -> str:
    raw = explicit_excerpt.strip()
    if not raw and excerpt_file:
        candidate = Path(excerpt_file)
        if candidate.exists():
            try:
                raw = candidate.read_text(encoding="utf-8", errors="replace").strip()
            except Exception:
                raw = ""
    if not raw:
        return ""
    cleaned = ANSI_ESCAPE_RE.sub("", raw).strip()
    if len(cleaned) > MAX_ERROR_EXCERPT_CHARS:
        cleaned = "...\n" + cleaned[-MAX_ERROR_EXCERPT_CHARS:].lstrip()
    return cleaned


def format_status_title(
    *,
    status: str,
    subject: str,
    environment_label: str,
    action: str,
    rollback_attempted: bool,
    rollback_result: str,
) -> str:
    success = status == "success"
    if not environment_label and action == "deploy":
        return f"✅ {subject} 部署完成" if success else f"❌ {subject} 部署失败"
    env_prefix = environment_label or "DEPLOY"
    if action == "rollback":
        return (
            f"【{env_prefix} 回滚✅】{subject} 已回滚"
            if success
            else f"【{env_prefix} 回滚❌】{subject} 回滚失败"
        )
    if success:
        return f"【{env_prefix} 发布✅】{subject} 已上线"
    if rollback_attempted and rollback_result == "success":
        return f"【{env_prefix} 发布❌ 已自动回滚】{subject}"
    if rollback_attempted and rollback_result == "failed":
        return f"【{env_prefix} 发布🚨 回滚失败需人工介入】{subject}"
    return f"【{env_prefix} 发布❌】{subject} 发布失败"


def build_markdown(
    *,
    status: str,
    subject: str,
    public_url: str,
    run_url: str,
    health_url: str,
    service_name: str,
    target_path: str,
    commit_short: str,
    phase: str,
    smoke_summary_text: str,
    rollback_text: str,
    release_note: str,
    environment_label: str = "",
    action: str = "deploy",
    actor: str = "",
    event_name: str = "",
    ref_name: str = "",
    pr_number: str = "",
    pr_url: str = "",
    pr_title: str = "",
    commit_subject: str = "",
    duration_text: str = "",
    deploy_mode: str = "",
    release_id: str = "",
    previous_release: str = "",
    backup_summary: str = "",
    rollback_command: str = "",
    rollback_url: str = "",
    rollback_attempted: bool = False,
    rollback_result: str = "",
    error_excerpt: str = "",
) -> str:
    if environment_label or action == "rollback":
        headline = format_status_title(
            status=status,
            subject=subject,
            environment_label=environment_label,
            action=action,
            rollback_attempted=rollback_attempted,
            rollback_result=rollback_result,
        )
    else:
        headline = "✅ {} 部署成功，已经上线".format(subject) if status == "success" else "❌ {} 这次没发成，线上可能还是旧版本".format(subject)

    lines = [
        "## 墨言回执",
        headline,
        "",
        "你现在只需要知道：",
    ]
    if environment_label:
        version_bits = [environment_label]
        if ref_name:
            version_bits.append(f"`{ref_name}`")
        version_bits.append(f"@ `{commit_short}`")
        if pr_number:
            pr_ref = f"[PR #{pr_number}]({pr_url})" if pr_url else f"PR #{pr_number}"
            version_bits.append(f"（{pr_ref}）")
        lines.append(f"- 环境与版本：{' '.join(version_bits)}")

    if status == "success":
        if release_note:
            lines.append(f"- 升级说明：{release_note}")
        if actor or duration_text or deploy_mode:
            meta_parts: list[str] = []
            if actor:
                trigger = f"@{actor}"
                if event_name:
                    trigger = f"{trigger}（{event_name}）"
                meta_parts.append(f"触发人：{trigger}")
            if deploy_mode:
                meta_parts.append(f"方式：{deploy_mode}")
            if duration_text:
                meta_parts.append(f"耗时：{duration_text}")
            lines.append(f"- 执行概况：{' ｜ '.join(meta_parts)}")
        if backup_summary:
            lines.append(f"- 备份与迁移：{backup_summary}")
        lines.append(f"- {smoke_summary_text}")
        lines.append(f"- 回滚路径：{rollback_text}")
        if rollback_command:
            lines.append(f"- 一键回滚命令：`{rollback_command}`")
        if rollback_url:
            lines.append(f"- 一键回滚入口：{rollback_url}")
        if public_url:
            lines.append(f"- 产品地址：{public_url}")
        lines.append(f"- 版本：{commit_short}")
    else:
        if release_note:
            lines.append(f"- 计划升级：{release_note}")
        if actor or duration_text or deploy_mode:
            meta_parts = []
            if actor:
                trigger = f"@{actor}"
                if event_name:
                    trigger = f"{trigger}（{event_name}）"
                meta_parts.append(f"触发人：{trigger}")
            if deploy_mode:
                meta_parts.append(f"方式：{deploy_mode}")
            if duration_text:
                meta_parts.append(f"耗时：{duration_text}")
            lines.append(f"- 执行概况：{' ｜ '.join(meta_parts)}")
        if backup_summary:
            lines.append(f"- 备份与迁移：{backup_summary}")
        lines.append(f"- 卡在：{phase_label(phase)}")
        lines.append(f"- 上线后检查：{smoke_summary_text}")
        lines.append(f"- 自动回滚：{rollback_text}")
        if rollback_command:
            lines.append(f"- 手动回滚命令：`{rollback_command}`")
        if rollback_url:
            lines.append(f"- 回滚工作流：{rollback_url}")
        if public_url:
            lines.append(f"- 对外地址暂时还是原来的：{public_url}")
        lines.append(f"- 计划发布版本：{commit_short}")

    lines.extend(["", "排查时再看：", f"- 发布记录：{run_url}"])
    if pr_number:
        pr_detail = f"#{pr_number}"
        if pr_title:
            pr_detail = f"{pr_detail} {pr_title}"
        if pr_url:
            pr_detail = f"{pr_detail} ({pr_url})"
        lines.append(f"- 关联 PR：{pr_detail}")
    if commit_subject:
        lines.append(f"- 提交摘要：{commit_subject}")
    if release_id:
        rel_line = f"{release_id}（上一版：{previous_release}）" if previous_release else release_id
        lines.append(f"- 发布目录：{rel_line}")
    if health_url:
        lines.append(f"- 检查入口：{health_url}")
    if service_name:
        lines.append(f"- 服务名：{service_name}")
    if target_path:
        lines.append(f"- 目标路径：{target_path}")
    if error_excerpt and status != "success":
        lines.extend(["", "失败日志摘录：", "```text", error_excerpt, "```"])
    return "\n".join(lines).strip() + "\n"


def build_plain_text(markdown: str) -> str:
    text = markdown.replace("## ", "").replace("**", "")
    return text


def build_feishu_text(
    *,
    status: str,
    subject: str,
    public_url: str,
    run_url: str,
    commit_short: str,
    ref_name: str,
    smoke_summary_text: str,
    phase: str,
    rollback_text: str,
    release_note: str,
    environment_label: str = "",
    action: str = "deploy",
    actor: str = "",
    pr_number: str = "",
    pr_url: str = "",
    duration_text: str = "",
    backup_summary: str = "",
    rollback_command: str = "",
    rollback_url: str = "",
    rollback_attempted: bool = False,
    rollback_result: str = "",
) -> str:
    header = format_status_title(
        status=status,
        subject=subject,
        environment_label=environment_label,
        action=action,
        rollback_attempted=rollback_attempted,
        rollback_result=rollback_result,
    )
    if status == "success":
        lines = [header]
        if environment_label:
            lines.append(f"env: {environment_label}")
        if release_note:
            lines.append(f"升级说明：{release_note}")
        lines.extend(
            [
                f"commit: {commit_short or 'unknown'}",
                f"ref: {ref_name or 'main'}",
            ]
        )
        if pr_number:
            lines.append(f"pr: #{pr_number}" + (f" ({pr_url})" if pr_url else ""))
        if actor:
            lines.append(f"actor: {actor}")
        if duration_text:
            lines.append(f"duration: {duration_text}")
        if backup_summary:
            lines.append(f"backup: {backup_summary}")
        lines.append(f"run: {run_url}")
        if public_url:
            lines.append(f"public: {public_url}")
        if smoke_summary_text:
            lines.append(f"smoke: {smoke_summary_text}")
        if rollback_command:
            lines.append(f"rollback_cmd: {rollback_command}")
        elif rollback_url:
            lines.append(f"rollback_url: {rollback_url}")
        return "\n".join(lines)

    lines = [header]
    if environment_label:
        lines.append(f"env: {environment_label}")
    if release_note:
        lines.append(f"计划升级：{release_note}")
    lines.extend(
        [
            f"phase: {phase or 'unknown'}",
            f"commit: {commit_short or 'unknown'}",
            f"ref: {ref_name or 'main'}",
        ]
    )
    if pr_number:
        lines.append(f"pr: #{pr_number}" + (f" ({pr_url})" if pr_url else ""))
    if actor:
        lines.append(f"actor: {actor}")
    if duration_text:
        lines.append(f"duration: {duration_text}")
    if backup_summary:
        lines.append(f"backup: {backup_summary}")
    lines.extend(
        [
            f"run: {run_url}",
            f"rollback: {rollback_text}",
        ]
    )
    if rollback_command:
        lines.append(f"rollback_cmd: {rollback_command}")
    elif rollback_url:
        lines.append(f"rollback_url: {rollback_url}")
    if public_url:
        lines.append(f"public: {public_url}")
    return "\n".join(lines)


def main() -> None:
    args = parse_args()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)

    smoke = load_json(args.smoke_file)

    github_repository = os.getenv("GITHUB_REPOSITORY", "")
    github_sha = os.getenv("GITHUB_SHA", "")
    commit_short = github_sha[:7] if github_sha else ""
    server_url = os.getenv("GITHUB_SERVER_URL", "https://github.com")
    run_id = os.getenv("GITHUB_RUN_ID", "")
    run_url = f"{server_url}/{github_repository}/actions/runs/{run_id}" if github_repository and run_id else ""
    commit_url = f"{server_url}/{github_repository}/commit/{github_sha}" if github_repository and github_sha else ""
    ref_name = os.getenv("GITHUB_REF_NAME", "")
    event_name = os.getenv("GITHUB_EVENT_NAME", "")
    subject = args.subject or repo_name(github_repository or "deploy")

    raw_environment = args.environment.strip() or os.getenv("DEPLOY_ENVIRONMENT", "").strip()
    environment, environment_label = normalize_environment(raw_environment)
    action = (args.action or os.getenv("DEPLOY_ACTION", "") or "deploy").strip().lower()
    if action not in {"deploy", "rollback"}:
        action = "deploy"
    actor = args.actor.strip() or os.getenv("GITHUB_ACTOR", "").strip()
    commit_subject = detect_commit_subject(github_sha)
    pr_number, pr_url, pr_title = detect_pr_metadata(
        explicit_number=args.pr_number,
        explicit_url=args.pr_url,
        explicit_title=args.pr_title,
        commit_subject=commit_subject,
        github_repository=github_repository,
        server_url=server_url,
    )
    started_at_raw = args.started_at.strip() or os.getenv("DEPLOY_STARTED_AT", "").strip()
    duration_seconds = compute_duration_seconds(args.duration_seconds, started_at_raw, now)
    duration_text = format_duration(duration_seconds)
    deploy_mode = args.deploy_mode.strip() or os.getenv("DEPLOY_MODE", "").strip()
    release_id = args.release_id.strip() or os.getenv("DEPLOY_RELEASE_ID", "").strip()
    previous_release = args.previous_release.strip() or os.getenv("DEPLOY_PREVIOUS_RELEASE", "").strip()
    backup_summary = args.backup_summary.strip() or os.getenv("DEPLOY_BACKUP_SUMMARY", "").strip()
    rollback_command = args.rollback_command.strip() or os.getenv("DEPLOY_ROLLBACK_COMMAND", "").strip()
    rollback_url = args.rollback_url.strip() or os.getenv("DEPLOY_ROLLBACK_URL", "").strip()
    error_excerpt = load_error_excerpt(args.error_excerpt, args.error_excerpt_file)

    rollback_attempted = to_bool(args.rollback_attempted)
    rollback_result = args.rollback_result.strip()
    smoke_summary_text = smoke_summary(smoke, args.status, args.phase)
    rollback_text = rollback_summary(rollback_attempted, rollback_result)
    release_note, release_note_source = build_release_note(subject)
    markdown = build_markdown(
        status=args.status,
        subject=subject,
        public_url=args.public_url.strip(),
        run_url=run_url,
        health_url=args.health_url.strip(),
        service_name=args.service_name.strip(),
        target_path=args.target_path.strip(),
        commit_short=commit_short or "unknown",
        phase=args.phase.strip(),
        smoke_summary_text=smoke_summary_text,
        rollback_text=rollback_text,
        release_note=release_note,
        environment_label=environment_label,
        action=action,
        actor=actor,
        event_name=event_name,
        ref_name=ref_name,
        pr_number=pr_number,
        pr_url=pr_url,
        pr_title=pr_title,
        commit_subject=commit_subject,
        duration_text=duration_text,
        deploy_mode=deploy_mode,
        release_id=release_id,
        previous_release=previous_release,
        backup_summary=backup_summary,
        rollback_command=rollback_command,
        rollback_url=rollback_url,
        rollback_attempted=rollback_attempted,
        rollback_result=rollback_result,
        error_excerpt=error_excerpt,
    )
    plain_text = build_plain_text(markdown)
    feishu_text = build_feishu_text(
        status=args.status,
        subject=subject,
        public_url=args.public_url.strip(),
        run_url=run_url,
        commit_short=commit_short or "unknown",
        ref_name=ref_name,
        smoke_summary_text=smoke_summary_text,
        phase=args.phase.strip(),
        rollback_text=rollback_text,
        release_note=release_note,
        environment_label=environment_label,
        action=action,
        actor=actor,
        pr_number=pr_number,
        pr_url=pr_url,
        duration_text=duration_text,
        backup_summary=backup_summary,
        rollback_command=rollback_command,
        rollback_url=rollback_url,
        rollback_attempted=rollback_attempted,
        rollback_result=rollback_result,
    )

    payload = {
        "schema_version": 2,
        "action": action,
        "status": args.status,
        "environment": environment or None,
        "environment_label": environment_label or None,
        "repo": github_repository,
        "repo_name": repo_name(github_repository or ""),
        "subject": subject,
        "actor": actor or None,
        "sha": github_sha,
        "commit_short": commit_short,
        "commit_url": commit_url,
        "commit_subject": commit_subject or None,
        "pr_number": pr_number or None,
        "pr_url": pr_url or None,
        "pr_title": pr_title or None,
        "run_url": run_url,
        "event_name": event_name,
        "ref_name": ref_name,
        "duration_seconds": duration_seconds,
        "duration_text": duration_text or None,
        "deploy_mode": deploy_mode or None,
        "release_id": release_id or None,
        "previous_release": previous_release or None,
        "backup_summary": backup_summary or None,
        "public_url": args.public_url.strip() or None,
        "health_url": args.health_url.strip() or None,
        "service_name": args.service_name.strip() or None,
        "target_path": args.target_path.strip() or None,
        "phase": args.phase.strip(),
        "phase_label": phase_label(args.phase.strip()),
        "rollback_attempted": rollback_attempted,
        "rollback_result": rollback_result or None,
        "rollback_summary": rollback_text,
        "rollback_command": rollback_command or None,
        "rollback_url": rollback_url or None,
        "error_excerpt": error_excerpt or None,
        "release_note": release_note,
        "release_note_source": release_note_source,
        "smoke_summary": smoke_summary_text,
        "release_smoke": smoke or None,
        "summary_markdown": markdown,
        "receipt_text": plain_text,
        "feishu_text": feishu_text,
        "antgather_dm_text": plain_text,
        "generated_at": now.isoformat(),
    }

    (output_dir / "deploy-report.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (output_dir / "deploy-report.md").write_text(markdown, encoding="utf-8")
    (output_dir / "release-note.txt").write_text(release_note + "\n", encoding="utf-8")
    (output_dir / "release-note-source.txt").write_text(release_note_source + "\n", encoding="utf-8")

    if args.legacy_receipt:
        Path(args.legacy_receipt).write_text(plain_text, encoding="utf-8")


if __name__ == "__main__":
    main()
