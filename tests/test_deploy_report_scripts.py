from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WRITE_REPORT = ROOT / "scripts" / "deploy" / "write_report.py"
NOTIFY_REPORT = ROOT / "scripts" / "deploy" / "notify_report.py"

spec = importlib.util.spec_from_file_location("notify_report", NOTIFY_REPORT)
notify_report = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(notify_report)

write_spec = importlib.util.spec_from_file_location("write_report", WRITE_REPORT)
write_report = importlib.util.module_from_spec(write_spec)
assert write_spec and write_spec.loader
write_spec.loader.exec_module(write_report)


class DeployReportScriptTests(unittest.TestCase):
    def test_write_report_exports_channel_texts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            smoke_path = tmp_path / "release-smoke.json"
            smoke_path.write_text(
                json.dumps(
                    {
                        "status": "success",
                        "summary": "上线后检查通过（HTTP 200）",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "GITHUB_REPOSITORY": "liuxiaotong/antgather",
                "GITHUB_SHA": "abcdef0123456789",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "12345",
                "GITHUB_REF_NAME": "main",
                "GITHUB_EVENT_NAME": "push",
                "DEPLOY_RELEASE_NOTE": "本次发布新增项目列表筛选入口",
            }
            subprocess.run(
                [
                    sys.executable,
                    str(WRITE_REPORT),
                    "--output-dir",
                    str(tmp_path / "artifacts"),
                    "--status",
                    "success",
                    "--subject",
                    "AntGather 前端",
                    "--public-url",
                    "https://antgather.knowlyr.com",
                    "--health-url",
                    "http://127.0.0.1:3100/projects",
                    "--service-name",
                    "antgather",
                    "--target-path",
                    "/var/www/antgather.knowlyr.com",
                    "--phase",
                    "completed",
                    "--rollback-attempted",
                    "false",
                    "--rollback-result",
                    "not_needed",
                    "--smoke-file",
                    str(smoke_path),
                    "--legacy-receipt",
                    str(tmp_path / "deploy-receipt.txt"),
                ],
                check=True,
                env=env,
            )

            report = json.loads((tmp_path / "artifacts" / "deploy-report.json").read_text(encoding="utf-8"))
            self.assertIn("✅ AntGather 前端 部署完成", report["feishu_text"])
            self.assertIn("升级说明：本次发布新增项目列表筛选入口", report["feishu_text"])
            self.assertIn("升级说明：本次发布新增项目列表筛选入口", report["antgather_dm_text"])
            self.assertEqual(report["release_note"], "本次发布新增项目列表筛选入口")
            self.assertEqual(report["release_note_source"], "manual")
            self.assertIn("commit: abcdef0", report["feishu_text"])
            self.assertIn("run: https://github.com/liuxiaotong/antgather/actions/runs/12345", report["feishu_text"])
            self.assertIn("墨言回执", report["antgather_dm_text"])
            self.assertEqual(report["health_url"], "http://127.0.0.1:3100/projects")
            self.assertEqual(
                (tmp_path / "artifacts" / "release-note.txt").read_text(encoding="utf-8").strip(),
                "本次发布新增项目列表筛选入口",
            )

    def test_notify_report_dry_run_writes_delivery_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            report_path = tmp_path / "deploy-report.json"
            report_path.write_text(
                json.dumps(
                    {
                        "repo": "liuxiaotong/antgather",
                        "status": "success",
                        "subject": "AntGather 前端",
                        "sha": "abcdef0",
                        "commit_short": "abcdef0",
                        "ref_name": "main",
                        "run_url": "https://github.com/liuxiaotong/antgather/actions/runs/12345",
                        "commit_url": "https://github.com/liuxiaotong/antgather/commit/abcdef0",
                        "public_url": "https://antgather.knowlyr.com/projects",
                        "health_url": "http://127.0.0.1:3100/projects",
                        "service_name": "antgather",
                        "target_path": "/var/www/antgather.knowlyr.com",
                        "smoke_summary": "上线后检查通过（HTTP 200）",
                        "release_note": "本次发布新增项目列表筛选入口",
                        "feishu_text": "✅ AntGather 前端 部署完成",
                        "antgather_dm_text": "墨言回执\n✅ 部署成功，已经上线",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            config_path = tmp_path / "feishu.yaml"
            config_path.write_text(
                "\n".join(
                    [
                        "bots:",
                        "  - bot_id: moyan",
                        '    app_id: "app-id"',
                        '    app_secret: "app-secret"',
                        '    owner_open_id: "ou_xxx"',
                        "    primary: true",
                    ]
                ),
                encoding="utf-8",
            )
            env_path = tmp_path / ".env"
            env_path.write_text("ANTGATHER_INTERNAL_TOKEN=token\n", encoding="utf-8")
            env = {
                **os.environ,
                "DEPLOY_NOTIFY_FEISHU": "true",
                "DEPLOY_NOTIFY_ANTGATHER": "true",
                "FEISHU_CONFIG_PATH": str(config_path),
                "ANTGATHER_ENV_PATH": str(env_path),
            }
            subprocess.run(
                [
                    sys.executable,
                    str(NOTIFY_REPORT),
                    "--report-json",
                    str(report_path),
                    "--output-dir",
                    str(tmp_path / "out"),
                    "--dry-run",
                ],
                check=True,
                env=env,
            )

            combined = json.loads((tmp_path / "out" / "deploy-notifications.json").read_text(encoding="utf-8"))
            self.assertEqual(combined["channels"]["feishu"]["status"], "accepted")
            self.assertEqual(combined["channels"]["antgather"]["status"], "accepted")
            self.assertEqual(combined["channels"]["feishu"]["msg_type"], "interactive")
            self.assertEqual(combined["channels"]["feishu"]["card_title"], "✅ AntGather 前端 部署完成")
            self.assertEqual(combined["channels"]["antgather"]["sub_type"], "assistant_receipt")
            self.assertEqual(combined["channels"]["antgather"]["card_type"], "receipt")
            self.assertTrue(combined["channels"]["antgather"]["native_card"])
            self.assertTrue((tmp_path / "out" / "feishu-notification.json").exists())
            self.assertTrue((tmp_path / "out" / "antgather-notification.json").exists())

    def test_notify_report_builds_native_cards(self) -> None:
        report = {
            "status": "success",
            "subject": "AntGather 后端 API",
            "sha": "3240c9165e4190e0252a247c9ad1ff7bdb26e5a2",
            "commit_short": "3240c91",
            "commit_url": "https://github.com/liuxiaotong/antgather/commit/3240c916",
            "run_url": "https://github.com/liuxiaotong/antgather/actions/runs/25629016854",
            "ref_name": "main",
            "public_url": "https://antgather.knowlyr.com/api/health",
            "health_url": "http://127.0.0.1:8200/health",
            "service_name": "antgather-api.service",
            "target_path": "/var/www/antgather-api",
            "release_note": "修复生产多机位冒烟脚本的后端发布目录定位逻辑",
            "smoke_summary": "AntGather 后端蓝绿切换后健康检查与三视角核心 smoke 均通过",
        }

        feishu_card = notify_report.build_feishu_card(report)
        self.assertEqual(feishu_card["header"]["template"], "green")
        self.assertEqual(feishu_card["header"]["title"]["content"], "✅ AntGather 后端 API 部署完成")
        self.assertIn("lark_md", json.dumps(feishu_card, ensure_ascii=False))
        self.assertIn("查看发布记录", json.dumps(feishu_card, ensure_ascii=False))

        antgather_card = notify_report.build_antgather_receipt_card(report)
        self.assertEqual(antgather_card["actor"], "墨言")
        self.assertEqual(antgather_card["tone"], "success")
        self.assertEqual(antgather_card["title"], "AntGather 后端 API 部署成功，已经上线")
        self.assertEqual(antgather_card["primary_url"], report["run_url"])
        self.assertEqual(antgather_card["version"], "3240c91")
        self.assertTrue(any(section["title"] == "你现在只需要知道" for section in antgather_card["sections"]))

    def test_notify_report_builds_silt_style_feishu_fallback(self) -> None:
        text = notify_report.report_text(
            {
                "status": "success",
                "subject": "Sentinel",
                "sha": "1234567890",
                "ref_name": "main",
                "run_url": "https://github.com/liuxiaotong/knowlyr-sentinel/actions/runs/1",
                "public_url": "https://sentinel.knowlyr.com",
                "smoke_summary": "上线后检查通过（HTTP 200）",
                "release_note": "发布通知会自动概括本次上线内容",
                "receipt_text": "墨言回执\n这是一段较长回执",
            },
            "feishu_text",
        )
        self.assertIn("✅ Sentinel 部署完成", text)
        self.assertIn("升级说明：发布通知会自动概括本次上线内容", text)
        self.assertIn("commit: 1234567", text)
        self.assertIn("ref: main", text)
        self.assertIn("smoke: 上线后检查通过（HTTP 200）", text)
        self.assertNotIn("墨言回执", text)

    def test_write_report_v2_fields_and_event_pr_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            smoke_path = tmp_path / "release-smoke.json"
            smoke_path.write_text(
                json.dumps(
                    {
                        "status": "success",
                        "observed_status": 200,
                        "summary": "本地验活通过（HTTP 200）；公网验活通过（HTTP 200）",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            event_path = tmp_path / "event.json"
            event_path.write_text(
                json.dumps(
                    {
                        "pull_request": {
                            "number": 42,
                            "html_url": "https://github.com/example-org/sample-api/pull/42",
                            "title": "feat: add health endpoint",
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "GITHUB_REPOSITORY": "example-org/sample-api",
                "GITHUB_SHA": "1122334455667788",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "98765",
                "GITHUB_REF_NAME": "main",
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_ACTOR": "octocat",
                "GITHUB_EVENT_PATH": str(event_path),
                "DEPLOY_RELEASE_NOTE": "新增标准化健康检查接口与只读指标探针",
            }
            subprocess.run(
                [
                    sys.executable,
                    str(WRITE_REPORT),
                    "--output-dir",
                    str(tmp_path / "artifacts"),
                    "--status",
                    "success",
                    "--action",
                    "deploy",
                    "--environment",
                    "prod",
                    "--duration-seconds",
                    "75",
                    "--deploy-mode",
                    "release-symlink",
                    "--release-id",
                    "20261219T093000Z-1122334",
                    "--previous-release",
                    "20261218T080000Z-0000aaa",
                    "--backup-summary",
                    "SQLite 热备已完成（app-release-20261219T093000Z-1122334.db.gz）",
                    "--rollback-command",
                    "gh workflow run rollback-prod.yml -R example-org/sample-api -f target_release=20261218T080000Z-0000aaa -f confirm=ROLLBACK-SAMPLE-API",
                    "--rollback-url",
                    "https://github.com/example-org/sample-api/actions/workflows/rollback-prod.yml",
                    "--subject",
                    "Sample API",
                    "--public-url",
                    "https://api.example.com",
                    "--health-url",
                    "http://127.0.0.1:8000/healthz",
                    "--service-name",
                    "sample-api.service",
                    "--target-path",
                    "/srv/sample-api",
                    "--phase",
                    "completed",
                    "--rollback-attempted",
                    "false",
                    "--rollback-result",
                    "available_if_needed",
                    "--smoke-file",
                    str(smoke_path),
                ],
                check=True,
                env=env,
            )

            report = json.loads((tmp_path / "artifacts" / "deploy-report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["schema_version"], 2)
            self.assertEqual(report["environment"], "production")
            self.assertEqual(report["environment_label"], "PROD")
            self.assertEqual(report["actor"], "octocat")
            self.assertEqual(report["pr_number"], "42")
            self.assertEqual(report["pr_url"], "https://github.com/example-org/sample-api/pull/42")
            self.assertEqual(report["duration_seconds"], 75)
            self.assertEqual(report["duration_text"], "1m 15s")
            self.assertEqual(report["deploy_mode"], "release-symlink")
            self.assertIn("【PROD 发布✅】Sample API 已上线", report["feishu_text"])
            self.assertIn("actor: octocat", report["feishu_text"])
            self.assertIn("duration: 1m 15s", report["feishu_text"])
            self.assertIn("rollback_cmd: gh workflow run rollback-prod.yml", report["feishu_text"])
            self.assertIn("一键回滚命令", report["summary_markdown"])

            feishu_card = notify_report.build_feishu_card(report)
            self.assertEqual(feishu_card["header"]["template"], "green")
            self.assertEqual(feishu_card["header"]["title"]["content"], "【PROD 发布✅】Sample API 已上线")
            card_blob = json.dumps(feishu_card, ensure_ascii=False)
            self.assertIn("`PROD`", card_blob)
            self.assertIn("PR #42", card_blob)
            self.assertIn("@octocat", card_blob)
            self.assertIn("耗时 1m 15s", card_blob)
            self.assertIn("SQLite 热备已完成", card_blob)
            self.assertIn("一键回滚", card_blob)
            self.assertIn("rollback-prod.yml", card_blob)

            antgather_card = notify_report.build_antgather_receipt_card(report)
            self.assertEqual(antgather_card["environment"], "PROD")
            self.assertIn("[PROD]", antgather_card["subtitle"])
            self.assertEqual(antgather_card["rollback_url"], report["rollback_url"])

    def test_write_report_failure_with_error_excerpt_and_rollback_titles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            excerpt_file = tmp_path / "error.txt"
            excerpt_file.write_text("\x1b[31mERROR: health check HTTP 502\x1b[0m\n", encoding="utf-8")
            env = {
                **os.environ,
                "GITHUB_REPOSITORY": "example-org/sample-api",
                "GITHUB_SHA": "deadbeef12345678",
                "GITHUB_RUN_ID": "555",
                "GITHUB_REF_NAME": "main",
                "GITHUB_ACTOR": "octocat",
                "DEPLOY_RELEASE_NOTE": "更新路由健康检查逻辑",
            }
            subprocess.run(
                [
                    sys.executable,
                    str(WRITE_REPORT),
                    "--output-dir",
                    str(tmp_path / "artifacts"),
                    "--status",
                    "failure",
                    "--environment",
                    "production",
                    "--subject",
                    "Sample API",
                    "--phase",
                    "health_check",
                    "--rollback-attempted",
                    "true",
                    "--rollback-result",
                    "success",
                    "--error-excerpt-file",
                    str(excerpt_file),
                ],
                check=True,
                env=env,
            )
            report = json.loads((tmp_path / "artifacts" / "deploy-report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["error_excerpt"], "ERROR: health check HTTP 502")
            card = notify_report.build_feishu_card(report)
            self.assertEqual(card["header"]["template"], "red")
            self.assertEqual(card["header"]["title"]["content"], "【PROD 发布❌ 已自动回滚】Sample API")
            self.assertIn("ERROR: health check HTTP 502", json.dumps(card, ensure_ascii=False))

            failed_rb = {**report, "rollback_result": "failed"}
            self.assertEqual(
                notify_report.build_feishu_card(failed_rb)["header"]["title"]["content"],
                "【PROD 发布🚨 回滚失败需人工介入】Sample API",
            )

            rb_action = {
                **report,
                "action": "rollback",
                "status": "success",
            }
            self.assertEqual(
                notify_report.build_feishu_card(rb_action)["header"]["title"]["content"],
                "【PROD 回滚✅】Sample API 已回滚",
            )

    def test_notify_report_feishu_webhook_dry_run_and_empty_config_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            report_path = tmp_path / "deploy-report.json"
            report_path.write_text(
                json.dumps(
                    {
                        "status": "success",
                        "environment": "staging",
                        "environment_label": "STAGING",
                        "subject": "Sample Web",
                        "sha": "abc1234",
                        "commit_short": "abc1234",
                        "ref_name": "main",
                        "actor": "octocat",
                        "duration_text": "38s",
                        "release_note": "优化页面首屏加载性能",
                        "smoke_summary": "蓝绿槽位 green 本地验活通过（HTTP 200）",
                        "rollback_command": "gh workflow run rollback-prod.yml -R example-org/sample-web -f confirm=ROLLBACK-SAMPLE-WEB",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "DEPLOY_NOTIFY_FEISHU": "true",
                "DEPLOY_NOTIFY_ANTGATHER": "true",
                "FEISHU_WEBHOOK_URL": "https://example.invalid/open-apis/bot/v2/hook/test-hook",
                "FEISHU_WEBHOOK_SECRET": "synthetic-webhook-sign-key",
                "FEISHU_CONFIG_PATH": "",
                "ANTGATHER_ENV_PATH": "",
            }
            env.pop("ANTGATHER_INTERNAL_TOKEN", None)
            subprocess.run(
                [
                    sys.executable,
                    str(NOTIFY_REPORT),
                    "--report-json",
                    str(report_path),
                    "--output-dir",
                    str(tmp_path / "out"),
                    "--dry-run",
                ],
                check=True,
                env=env,
            )
            combined = json.loads((tmp_path / "out" / "deploy-notifications.json").read_text(encoding="utf-8"))
            feishu = combined["channels"]["feishu"]
            antgather = combined["channels"]["antgather"]
            self.assertEqual(feishu["status"], "accepted")
            self.assertEqual(feishu["delivery_mode"], "webhook")
            self.assertTrue(feishu["signed"])
            self.assertEqual(feishu["card_title"], "【STAGING 发布✅】Sample Web 已上线")
            # Ensure webhook URL / secret are never persisted into notification artifacts.
            serialized = json.dumps(combined, ensure_ascii=False)
            self.assertNotIn("example.invalid", serialized)
            self.assertNotIn("synthetic-webhook-sign-key", serialized)
            # Empty ANTGATHER_ENV_PATH must not fall back to legacy path.
            self.assertEqual(antgather["status"], "skipped")
            self.assertEqual(antgather["env_path"], "")

    def test_write_report_skips_llm_gracefully_when_base_url_empty_or_invalid(self) -> None:
        # Ensure LLM base URL resolution never hardcodes any default endpoint URL.
        llm_src = inspect.getsource(write_report.resolve_llm_base_url) + inspect.getsource(write_report.llm_release_note)
        self.assertNotIn("http://", llm_src)
        self.assertNotIn("https://", llm_src)

        # Unit-test resolve_llm_base_url fallback order and validation.
        saved = {
            key: os.environ.get(key)
            for key in (
                "RELEASE_NOTE_LLM_BASE_URL",
                "RELEASE_NOTE_LLM_DEFAULT_BASE_URL",
                "OPENAI_BASE_URL",
                "LLM_PROXY_BASE_URL",
            )
        }
        try:
            for key in saved:
                os.environ.pop(key, None)
            self.assertEqual(write_report.resolve_llm_base_url(), "")

            os.environ["RELEASE_NOTE_LLM_BASE_URL"] = "   "
            self.assertEqual(write_report.resolve_llm_base_url(), "")

            os.environ["RELEASE_NOTE_LLM_BASE_URL"] = "not-a-valid-url"
            self.assertEqual(write_report.resolve_llm_base_url(), "")

            os.environ["RELEASE_NOTE_LLM_BASE_URL"] = "/relative/path"
            self.assertEqual(write_report.resolve_llm_base_url(), "")

            os.environ["RELEASE_NOTE_LLM_BASE_URL"] = ""
            os.environ["RELEASE_NOTE_LLM_DEFAULT_BASE_URL"] = "https://llm.example.invalid/v1/"
            self.assertEqual(write_report.resolve_llm_base_url(), "https://llm.example.invalid/v1")

            os.environ["RELEASE_NOTE_LLM_DEFAULT_BASE_URL"] = ""
            os.environ["OPENAI_BASE_URL"] = "https://openai.example.invalid/v1/"
            self.assertEqual(write_report.resolve_llm_base_url(), "https://openai.example.invalid/v1")
        finally:
            for key, val in saved.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val

        # End-to-end subprocess check: API key set + empty/invalid base URL must NOT crash write_report.py.
        for bad_base_url in ("", "   ", "invalid-scheme://", "/chat"):
            with self.subTest(bad_base_url=bad_base_url), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                env = {
                    **os.environ,
                    "GITHUB_REPOSITORY": "example-org/sample-api",
                    "GITHUB_SHA": "abcdef0123456789",
                    "GITHUB_RUN_ID": "42",
                    "GITHUB_REF_NAME": "main",
                    "RELEASE_NOTE_LLM_API_KEY": "synthetic-test-key",
                    "RELEASE_NOTE_LLM_BASE_URL": bad_base_url,
                }
                for key in (
                    "DEPLOY_RELEASE_NOTE",
                    "RELEASE_NOTE",
                    "MANUAL_RELEASE_NOTE",
                    "RELEASE_NOTE_LLM_DEFAULT_BASE_URL",
                    "OPENAI_BASE_URL",
                    "LLM_PROXY_BASE_URL",
                ):
                    env.pop(key, None)
                res = subprocess.run(
                    [
                        sys.executable,
                        str(WRITE_REPORT),
                        "--output-dir",
                        str(tmp_path / "artifacts"),
                        "--status",
                        "success",
                        "--environment",
                        "production",
                        "--subject",
                        "Sample API",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertIn("LLM release note skipped", res.stdout)
                report = json.loads((tmp_path / "artifacts" / "deploy-report.json").read_text(encoding="utf-8"))
                self.assertNotEqual(report["release_note_source"], "llm")
                self.assertTrue(report["release_note"])


if __name__ == "__main__":
    unittest.main()
