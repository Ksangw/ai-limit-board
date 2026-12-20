#!/usr/bin/env python3
"""Unit tests for scripts/fetch_limits.py and scripts/update_muse.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "scripts"))

import fetch_limits  # noqa: E402
import update_agy  # noqa: E402
import update_muse  # noqa: E402


FIXED_NOW = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
FAKE_GIST_ID = "0" * 32
FAKE_GIST_TOKEN = "fake-gist-token"


class TestFetchLimits(unittest.TestCase):
    def test_no_tokens_preserves_muse_and_marks_four_unconfigured(self) -> None:
        existing = {
            "schema_version": 1,
            "items": {
                "muse": {
                    "label": "Muse",
                    "short_label": "MUS",
                    "status": "ok",
                    "remaining_pct": 81.5,
                    "reset_at": "2026-12-27T00:00:00Z",
                    "updated_at": "2026-12-19T23:45:00Z",
                }
            },
        }
        managed, rotated = fetch_limits.collect_all_managed({}, existing, FIXED_NOW)
        doc = fetch_limits.build_usage_document(existing, managed, FIXED_NOW)

        self.assertEqual(rotated, {})
        for key in fetch_limits.MANAGED_KEYS:
            self.assertEqual(doc["items"][key]["status"], "unconfigured")
            self.assertIsNone(doc["items"][key]["remaining_pct"])
            self.assertEqual(doc["items"][key]["ring_pct"], 0)
            self.assertEqual(doc["items"][key]["display_pct"], "--")

        muse = doc["items"]["muse"]
        self.assertEqual(muse["status"], "ok")
        self.assertEqual(muse["remaining_pct"], 81.5)
        self.assertEqual(muse["ring_pct"], 82)
        self.assertEqual(muse["display_pct"], "82%")
        self.assertEqual(muse["reset_kst"], "12/27 09:00")
        self.assertEqual(muse["updated_kst"], "12/20 08:45")

    def test_parse_codex_usage_picks_tightest_window(self) -> None:
        payload = {
            "rate_limit": {
                "primary_window": {
                    "used_percent": 24,
                    "limit_window_seconds": 18000,
                    "reset_at": 1797735600,  # 2026-12-20T03:00:00Z -> KST 12/20 12:00
                },
                "secondary_window": {
                    "used_percent": 85,
                    "limit_window_seconds": 604800,
                    "reset_at": 1798329600,  # 2026-12-27T00:00:00Z -> KST 12/27 09:00
                },
            }
        }
        item = fetch_limits.parse_codex_usage(payload, FIXED_NOW)
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["bottleneck_window"], "weekly")
        self.assertEqual(item["remaining_pct"], 15.0)
        self.assertEqual(item["ring_pct"], 15)
        self.assertEqual(item["display_pct"], "15%")
        self.assertEqual(item["reset_kst"], "12/27 09:00")
        self.assertEqual(item["windows"]["session_5h"]["remaining_pct"], 76.0)
        self.assertEqual(item["windows"]["weekly"]["remaining_pct"], 15.0)

    def test_parse_claude_usage(self) -> None:
        payload = {
            "five_hour": {
                "utilization": 33.0,
                "resets_at": "2026-12-20T07:00:00.528743+00:00",
            },
            "seven_day": {
                "utilization": 13.0,
                "resets_at": "2026-12-25T00:59:59+00:00",
            },
            "seven_day_sonnet": {
                "utilization": 5.0,
                "resets_at": "2026-12-24T03:00:00Z",
            },
        }
        item = fetch_limits.parse_claude_usage(payload, FIXED_NOW)
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["bottleneck_window"], "session_5h")
        self.assertEqual(item["remaining_pct"], 67.0)
        self.assertEqual(item["ring_pct"], 67)
        self.assertEqual(item["display_pct"], "67%")
        self.assertEqual(item["reset_kst"], "12/20 16:00")
        self.assertEqual(item["windows"]["weekly"]["remaining_pct"], 87.0)
        self.assertEqual(item["windows"]["weekly_sonnet"]["remaining_pct"], 95.0)

    def test_parse_antigravity_quota_summary(self) -> None:
        payload = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "window": "weekly",
                            "resetTime": "2026-12-24T12:00:00Z",
                            "remainingFraction": 0.85,
                        },
                        {
                            "bucketId": "gemini-5h",
                            "window": "5h",
                            "resetTime": "2026-12-20T05:30:00Z",
                            "remainingFraction": 0.60,
                        },
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {
                            "bucketId": "3p-weekly",
                            "window": "weekly",
                            "resetTime": "2026-12-27T00:00:00Z",
                            "remainingFraction": 0.92,
                        },
                        {
                            "bucketId": "3p-5h",
                            "window": "5h",
                            "resetTime": "2026-12-20T04:00:00Z",
                            "remainingFraction": 0.40,
                        },
                    ],
                },
            ]
        }
        parsed = fetch_limits.parse_agy_quota_summary(payload, FIXED_NOW)
        self.assertEqual(parsed["antigravity_gemini"]["remaining_pct"], 60.0)
        self.assertEqual(parsed["antigravity_gemini"]["reset_kst"], "12/20 14:30")
        self.assertEqual(parsed["antigravity_gemini"]["windows"]["weekly"]["remaining_pct"], 85.0)
        self.assertEqual(parsed["antigravity_claude"]["remaining_pct"], 40.0)
        self.assertEqual(parsed["antigravity_claude"]["reset_kst"], "12/20 13:00")

    def test_parse_antigravity_models_fallback_handles_exhausted_zero(self) -> None:
        payload = {
            "models": {
                "gemini-3.5-flash": {
                    "displayName": "Gemini 3.5 Flash",
                    "quotaInfo": {
                        "remainingFraction": 0.95,
                        "resetTime": "2026-12-20T18:00:00Z",
                        "isExhausted": False,
                    },
                },
                "claude-sonnet-4-6": {
                    "displayName": "Claude Sonnet 4.6",
                    "quotaInfo": {
                        # Protobuf omits remainingFraction when 0.0
                        "resetTime": "2026-12-20T10:00:00Z",
                        "isExhausted": True,
                    },
                },
            }
        }
        parsed = fetch_limits.parse_agy_available_models(payload, FIXED_NOW)
        self.assertEqual(parsed["antigravity_gemini"]["remaining_pct"], 95.0)
        self.assertEqual(parsed["antigravity_claude"]["remaining_pct"], 0.0)
        self.assertEqual(parsed["antigravity_claude"]["display_pct"], "0%")
        self.assertEqual(parsed["antigravity_claude"]["reset_kst"], "12/20 19:00")

    def test_claude_401_triggers_refresh_and_records_rotated_secret(self) -> None:
        rotated: dict[str, str] = {}
        call_log: list[tuple[str, str, dict[str, str]]] = []

        def fake_http(method: str, url: str, **kwargs):
            call_log.append((method, url, kwargs.get("headers") or {}))
            if url == fetch_limits.CLAUDE_USAGE_URL and len(call_log) == 1:
                raise fetch_limits.ApiError("auth_error", "HTTP 401 인증 실패", 401)
            if url == fetch_limits.CLAUDE_TOKEN_URL:
                return {
                    "access_token": "new-claude-access",
                    "refresh_token": "new-claude-refresh",
                }
            if url == fetch_limits.CLAUDE_USAGE_URL:
                return {
                    "five_hour": {"utilization": 20.0, "resets_at": "2026-12-20T05:00:00Z"},
                    "seven_day": {"utilization": 10.0, "resets_at": "2026-12-27T00:00:00Z"},
                }
            raise AssertionError(f"Unexpected URL: {url}")

        env = {
            "CLAUDE_OAUTH_ACCESS_TOKEN": "expired-access",
            "CLAUDE_OAUTH_REFRESH_TOKEN": "old-refresh",
        }
        with mock.patch.object(fetch_limits, "http_json_request", side_effect=fake_http):
            item = fetch_limits.fetch_claude_code(env, FIXED_NOW, rotated)

        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["remaining_pct"], 80.0)
        self.assertEqual(rotated["CLAUDE_OAUTH_ACCESS_TOKEN"], "new-claude-access")
        self.assertEqual(rotated["CLAUDE_OAUTH_REFRESH_TOKEN"], "new-claude-refresh")
        # Ensure required Claude Code headers were sent (usage vs OAuth token refresh)
        self.assertEqual(call_log[0][2]["anthropic-beta"], fetch_limits.CLAUDE_OAUTH_BETA)
        self.assertTrue(call_log[0][2]["User-Agent"].startswith("claude-code/"))
        self.assertEqual(call_log[1][1], "https://platform.claude.com/v1/oauth/token")
        self.assertEqual(call_log[1][2]["User-Agent"], fetch_limits.CLAUDE_TOKEN_DEFAULT_USER_AGENT)
        # Ensure no secret token leaks into item payload
        serialized = json.dumps(item)
        self.assertNotIn("new-claude-access", serialized)
        self.assertNotIn("new-claude-refresh", serialized)

    def test_partial_failure_preserves_stale_and_other_providers(self) -> None:
        existing = {
            "schema_version": 1,
            "items": {
                "codex": {
                    "label": "Codex",
                    "short_label": "CDX",
                    "status": "ok",
                    "remaining_pct": 55.0,
                    "ring_pct": 55,
                    "display_pct": "55%",
                    "reset_at": "2026-12-20T04:00:00Z",
                    "reset_kst": "12/20 13:00",
                    "updated_at": "2026-12-19T23:45:00Z",
                    "updated_kst": "12/20 08:45",
                    "bottleneck_window": "session_5h",
                    "windows": {"session_5h": fetch_limits.empty_window(), "weekly": fetch_limits.empty_window()},
                    "error": None,
                },
                "muse": {
                    "label": "Muse",
                    "short_label": "MUS",
                    "status": "ok",
                    "remaining_pct": 70.0,
                    "reset_at": "2026-12-27T00:00:00Z",
                    "updated_at": "2026-12-19T23:00:00Z",
                },
            },
        }
        with mock.patch.object(
            fetch_limits,
            "fetch_codex",
            side_effect=fetch_limits.ApiError("rate_limited", "HTTP 429 요청 한도 초과", 429),
        ), mock.patch.object(
            fetch_limits,
            "fetch_claude_code",
            return_value=fetch_limits.parse_claude_usage(
                {"five_hour": {"utilization": 10.0, "resets_at": "2026-12-20T05:00:00Z"}},
                FIXED_NOW,
            ),
        ), mock.patch.object(
            fetch_limits,
            "fetch_antigravity_both",
            return_value=None,
        ):
            managed, _ = fetch_limits.collect_all_managed({}, existing, FIXED_NOW, preserve_stale=True)
            doc = fetch_limits.build_usage_document(existing, managed, FIXED_NOW)

        # Codex stays stale with previous 55% instead of blanking out
        self.assertEqual(doc["items"]["codex"]["status"], "stale")
        self.assertEqual(doc["items"]["codex"]["remaining_pct"], 55.0)
        self.assertEqual(doc["items"]["codex"]["error"]["code"], "rate_limited")
        # Claude Code succeeded
        self.assertEqual(doc["items"]["claude_code"]["status"], "ok")
        self.assertEqual(doc["items"]["claude_code"]["remaining_pct"], 90.0)
        # Muse remained completely intact
        self.assertEqual(doc["items"]["muse"]["remaining_pct"], 70.0)

    def test_gist_mode_reads_muse_json_and_patches_only_usage_json(self) -> None:
        calls: list[tuple[str, str, dict, dict | None]] = []
        previous_usage = {
            "schema_version": 1,
            "items": {
                "codex": {"status": "ok", "remaining_pct": 55.0},
                "muse": {"status": "ok", "remaining_pct": 10.0},
            },
        }
        muse_file = {
            "label": "Muse",
            "short_label": "MUS",
            "status": "ok",
            "remaining_pct": 64.5,
            "reset_at": "2026-12-27T00:00:00Z",
        }

        def fake_http(method: str, url: str, **kwargs):
            calls.append((method, url, kwargs.get("headers") or {}, kwargs.get("json_body")))
            if method == "GET" and url == f"https://api.github.com/gists/{FAKE_GIST_ID}":
                return {
                    "files": {
                        "usage.json": {"content": json.dumps(previous_usage)},
                        "muse.json": {"content": json.dumps(muse_file)},
                    }
                }
            if method == "PATCH" and url == f"https://api.github.com/gists/{FAKE_GIST_ID}":
                return {"id": FAKE_GIST_ID}
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        buf = io.StringIO()
        env = {"GIST_ID": FAKE_GIST_ID, "GIST_TOKEN": FAKE_GIST_TOKEN}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            fetch_limits, "http_json_request", side_effect=fake_http
        ), contextlib.redirect_stdout(buf):
            rc = fetch_limits.main(["--gist"])

        self.assertEqual(rc, 0)
        patches = [c for c in calls if c[0] == "PATCH"]
        self.assertEqual(len(patches), 1)
        _, _, patch_headers, patch_body = patches[0]
        self.assertEqual(patch_headers["Authorization"], f"Bearer {FAKE_GIST_TOKEN}")
        assert patch_body is not None
        self.assertEqual(set(patch_body["files"].keys()), {"usage.json"})

        written = json.loads(patch_body["files"]["usage.json"]["content"])
        self.assertEqual(written["items"]["codex"]["status"], "unconfigured")
        self.assertEqual(written["items"]["muse"]["remaining_pct"], 64.5)
        self.assertEqual(written["items"]["muse"]["ring_pct"], 65)
        self.assertEqual(written["items"]["muse"]["reset_kst"], "12/27 09:00")

    def test_gist_mode_falls_back_to_previous_usage_muse_when_muse_json_missing(self) -> None:
        patched_bodies: list[dict] = []
        previous_usage = {
            "schema_version": 1,
            "items": {
                "muse": {
                    "label": "Muse",
                    "short_label": "MUS",
                    "status": "ok",
                    "remaining_pct": 70.0,
                    "reset_at": "2026-12-27T00:00:00Z",
                }
            },
        }

        def fake_http(method: str, url: str, **kwargs):
            if method == "GET":
                return {"files": {"usage.json": {"content": json.dumps(previous_usage)}}}
            if method == "PATCH":
                patched_bodies.append(kwargs["json_body"])
                return {"id": FAKE_GIST_ID}
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        env = {"GIST_ID": FAKE_GIST_ID, "GIST_TOKEN": FAKE_GIST_TOKEN}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            fetch_limits, "http_json_request", side_effect=fake_http
        ), contextlib.redirect_stdout(io.StringIO()):
            rc = fetch_limits.main(["--gist"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(patched_bodies), 1)
        written = json.loads(patched_bodies[0]["files"]["usage.json"]["content"])
        self.assertEqual(written["items"]["muse"]["remaining_pct"], 70.0)

    def test_gist_mode_without_config_skips_network(self) -> None:
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            fetch_limits,
            "http_json_request",
            side_effect=AssertionError("Network must not be called without Gist config"),
        ), contextlib.redirect_stdout(buf):
            rc = fetch_limits.main(["--gist"])

        self.assertEqual(rc, 0)
        self.assertIn("GIST_ID", buf.getvalue())

    def test_gist_mode_invalid_id_returns_1(self) -> None:
        env = {"GIST_ID": "../evil", "GIST_TOKEN": FAKE_GIST_TOKEN}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            fetch_limits,
            "http_json_request",
            side_effect=AssertionError("Network must not be called for invalid GIST_ID"),
        ), contextlib.redirect_stdout(io.StringIO()):
            rc = fetch_limits.main(["--gist"])

        self.assertEqual(rc, 1)

    def test_gist_mode_read_failure_returns_1_without_patch(self) -> None:
        calls: list[str] = []

        def fake_http(method: str, url: str, **kwargs):
            calls.append(method)
            if method == "GET":
                raise fetch_limits.ApiError("auth_error", "HTTP 401 인증 실패", 401)
            raise AssertionError(f"PATCH must not run after GET failure: {method}")

        env = {"GIST_ID": FAKE_GIST_ID, "GIST_TOKEN": FAKE_GIST_TOKEN}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            fetch_limits, "http_json_request", side_effect=fake_http
        ), contextlib.redirect_stdout(io.StringIO()):
            rc = fetch_limits.main(["--gist"])

        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["GET"])

    def test_update_muse_gist_patches_only_muse_json(self) -> None:
        calls: list[tuple[str, str, dict | None]] = []

        def fake_http(method: str, url: str, **kwargs):
            calls.append((method, url, kwargs.get("json_body")))
            return {"id": FAKE_GIST_ID}

        env = {"GIST_ID": FAKE_GIST_ID, "GIST_TOKEN": FAKE_GIST_TOKEN}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            fetch_limits, "http_json_request", side_effect=fake_http
        ), contextlib.redirect_stdout(io.StringIO()):
            rc = update_muse.main(
                [
                    "--gist",
                    "--used-pct",
                    "25.5",
                    "--reset-at",
                    "2026-12-27T00:00:00Z",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        method, url, body = calls[0]
        self.assertEqual(method, "PATCH")
        self.assertEqual(url, f"https://api.github.com/gists/{FAKE_GIST_ID}")
        assert body is not None
        self.assertEqual(set(body["files"].keys()), {"muse.json"})
        muse_item = json.loads(body["files"]["muse.json"]["content"])
        self.assertEqual(muse_item["remaining_pct"], 74.5)
        self.assertEqual(muse_item["ring_pct"], 75)
        self.assertEqual(muse_item["display_pct"], "75%")

    def test_update_muse_local_output_and_bad_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            muse_path = Path(tmp) / "muse.json"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = update_muse.main(
                    [
                        "--remaining-pct",
                        "64.5",
                        "--output",
                        str(muse_path),
                    ]
                )
            self.assertEqual(rc, 0)
            saved = json.loads(muse_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["ring_pct"], 65)
            self.assertEqual(saved["remaining_pct"], 64.5)

        with contextlib.redirect_stderr(io.StringIO()):
            rc_bad = update_muse.main(["--remaining-pct", "50", "--reset-at", "not-a-date"])
        self.assertEqual(rc_bad, 2)

    def test_redacted_summary_hides_values(self) -> None:
        doc = {
            "updated_at": "2026-12-20T00:00:00Z",
            "updated_kst": "12/20 09:00",
            "items": {
                "codex": {
                    "status": "ok",
                    "remaining_pct": 76.0,
                    "display_pct": "76%",
                    "reset_kst": "12/20 14:00",
                    "error": None,
                },
                "claude_code": {
                    "status": "stale",
                    "remaining_pct": 42.0,
                    "display_pct": "42%",
                    "reset_kst": "12/20 15:00",
                    "error": {"code": "rate_limited", "message": "HTTP 429 detail 76"},
                },
                "antigravity_gemini": {"status": "unconfigured", "display_pct": "--", "reset_kst": "--", "error": None},
                "antigravity_claude": {"status": "unconfigured", "display_pct": "--", "reset_kst": "--", "error": None},
                "muse": {"status": "waiting_push", "display_pct": "--", "reset_kst": "--", "error": None},
            },
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fetch_limits.print_summary(doc, [], redact=True)
        output = buf.getvalue()
        self.assertNotIn("76", output)
        self.assertNotIn("42", output)
        self.assertNotIn("12/20 09:00", output)
        self.assertNotIn("12/20 14:00", output)
        self.assertIn("status=ok", output)
        self.assertIn("err=rate_limited", output)

    def test_add_mask_for_rotated_tokens_in_actions(self) -> None:
        claude_calls = 0

        def fake_http(method: str, url: str, **kwargs):
            nonlocal claude_calls
            if method == "GET" and url == f"https://api.github.com/gists/{FAKE_GIST_ID}":
                return {"files": {}}
            if method == "PATCH" and url == f"https://api.github.com/gists/{FAKE_GIST_ID}":
                return {"id": FAKE_GIST_ID}
            if url == fetch_limits.CLAUDE_USAGE_URL:
                claude_calls += 1
                if claude_calls == 1:
                    raise fetch_limits.ApiError("auth_error", "HTTP 401 인증 실패", 401)
                return {
                    "five_hour": {"utilization": 25.0, "resets_at": "2026-12-20T05:00:00Z"},
                    "seven_day": {"utilization": 10.0, "resets_at": "2026-12-27T00:00:00Z"},
                }
            if url == fetch_limits.CLAUDE_TOKEN_URL:
                return {
                    "access_token": "new-claude-access",
                    "refresh_token": "new-claude-refresh",
                }
            raise AssertionError(f"Unexpected call: {method} {url}")

        env = {
            "GIST_ID": FAKE_GIST_ID,
            "GIST_TOKEN": FAKE_GIST_TOKEN,
            "CLAUDE_OAUTH_ACCESS_TOKEN": "expired-access",
            "CLAUDE_OAUTH_REFRESH_TOKEN": "old-refresh",
            "GITHUB_ACTIONS": "true",
        }
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            fetch_limits, "http_json_request", side_effect=fake_http
        ), contextlib.redirect_stdout(buf):
            rc = fetch_limits.main(["--gist"])

        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("::add-mask::new-claude-access", out)
        self.assertIn("::add-mask::new-claude-refresh", out)
        # Ensure percentage values are redacted under GITHUB_ACTIONS=true
        self.assertNotIn("75%", out)
        self.assertIn("rotated_secrets_keys=CLAUDE_OAUTH_ACCESS_TOKEN, CLAUDE_OAUTH_REFRESH_TOKEN", out)

    def test_antigravity_end_to_end_fallback_to_available_models(self) -> None:
        rotated: dict[str, str] = {}
        urls_called: list[str] = []

        def fake_http(method: str, url: str, **kwargs):
            urls_called.append(url)
            if url.endswith(fetch_limits.AGY_LOAD_CODE_ASSIST_PATH):
                return {"cloudaicompanionProject": "proj-demo-123"}
            if url.endswith(fetch_limits.AGY_QUOTA_SUMMARY_PATH):
                raise fetch_limits.ApiError("http_error", "HTTP 404", 404)
            if url.endswith(fetch_limits.AGY_AVAILABLE_MODELS_PATH):
                self.assertEqual(kwargs.get("json_body"), {"project": "proj-demo-123"})
                return {
                    "models": {
                        "gemini-3-pro": {
                            "displayName": "Gemini 3 Pro",
                            "quotaInfo": {
                                "remainingFraction": 0.72,
                                "resetTime": "2026-12-20T06:00:00Z",
                            },
                        },
                        "claude-opus-4-6": {
                            "displayName": "Claude Opus 4.6",
                            "quotaInfo": {
                                "remainingFraction": 0.35,
                                "resetTime": "2026-12-20T05:00:00Z",
                            },
                        },
                    }
                }
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(fetch_limits, "http_json_request", side_effect=fake_http):
            res = fetch_limits.fetch_antigravity_both(
                {"AGY_ACCESS_TOKEN": "demo-google-token"},
                FIXED_NOW,
                rotated,
            )

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(len(urls_called), 3)
        self.assertEqual(res["antigravity_gemini"]["remaining_pct"], 72.0)
        self.assertEqual(res["antigravity_claude"]["remaining_pct"], 35.0)
        # Ensure project_id never leaks into usage.json output
        self.assertNotIn("proj-demo-123", json.dumps(res))

    def test_codex_401_refresh_sends_user_agent_header(self) -> None:
        rotated: dict[str, str] = {}
        call_log: list[tuple[str, str, dict[str, str]]] = []

        def fake_http(method: str, url: str, **kwargs):
            call_log.append((method, url, kwargs.get("headers") or {}))
            if url == fetch_limits.CODEX_USAGE_URL and len(call_log) == 1:
                raise fetch_limits.ApiError("auth_error", "HTTP 401 인증 실패", 401)
            if url == fetch_limits.CODEX_TOKEN_URL:
                return {"access_token": "new-codex-access", "refresh_token": "new-codex-refresh"}
            if url == fetch_limits.CODEX_USAGE_URL:
                return {
                    "rate_limit": {
                        "primary_window": {"used_percent": 10, "reset_at": 1797735600},
                    }
                }
            raise AssertionError(f"Unexpected URL: {url}")

        env = {
            "CODEX_ACCESS_TOKEN": "expired-codex",
            "CODEX_REFRESH_TOKEN": "old-codex-refresh",
        }
        with mock.patch.object(fetch_limits, "http_json_request", side_effect=fake_http):
            item = fetch_limits.fetch_codex(env, FIXED_NOW, rotated)

        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["remaining_pct"], 90.0)
        self.assertEqual(call_log[1][1], fetch_limits.CODEX_TOKEN_URL)
        self.assertEqual(call_log[1][2]["User-Agent"], fetch_limits.CODEX_DEFAULT_USER_AGENT)
        self.assertEqual(rotated["CODEX_REFRESH_TOKEN"], "new-codex-refresh")

    def test_parse_agy_cli_usage_json_snake_case_payload(self) -> None:
        cli_payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.9365,
                                    "reset_time": "2026-12-26T15:30:27Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.974,
                                    "reset_time": "2026-12-20T06:41:22Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.4768,
                                    "reset_time": "2026-12-26T09:43:54Z",
                                },
                                {
                                    "id": "3p-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 1,
                                },
                            ],
                        },
                    ]
                },
            },
        }
        doc = update_agy.build_agy_document(cli_payload, FIXED_NOW)
        gem = doc["antigravity_gemini"]
        cld = doc["antigravity_claude"]

        self.assertEqual(gem["bottleneck_window"], "weekly")
        self.assertEqual(gem["remaining_pct"], 93.7)
        self.assertEqual(gem["ring_pct"], 94)
        self.assertEqual(gem["display_pct"], "94%")
        self.assertEqual(gem["reset_kst"], "12/27 00:30")
        self.assertEqual(gem["windows"]["session_5h"]["remaining_pct"], 97.4)

        self.assertEqual(cld["bottleneck_window"], "weekly")
        self.assertEqual(cld["remaining_pct"], 47.7)
        self.assertEqual(cld["ring_pct"], 48)
        self.assertEqual(cld["display_pct"], "48%")
        self.assertEqual(cld["reset_kst"], "12/26 18:43")
        self.assertEqual(cld["windows"]["session_5h"]["remaining_pct"], 100.0)
        self.assertEqual(cld["windows"]["session_5h"]["reset_kst"], "--")

    def test_update_agy_gist_patches_only_agy_json_and_reads_env_file(self) -> None:
        calls: list[tuple[str, str, dict | None]] = []
        cli_payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.88, "reset_time": "2026-12-20T05:00:00Z"}
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.42, "reset_time": "2026-12-27T00:00:00Z"}
                            ],
                        },
                    ]
                },
            },
        }

        def fake_http(method: str, url: str, **kwargs):
            calls.append((method, url, kwargs.get("json_body")))
            return {"id": FAKE_GIST_ID}

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "gist.conf"
            env_file.write_text(
                f"# comment\nGIST_ID={FAKE_GIST_ID}\nGIST_TOKEN=\"{FAKE_GIST_TOKEN}\"\n",
                encoding="utf-8",
            )
            in_json = Path(tmp) / "agy_raw.json"
            in_json.write_text(json.dumps(cli_payload), encoding="utf-8")
            log_file = Path(tmp) / "agy.log"

            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                fetch_limits, "http_json_request", side_effect=fake_http
            ), contextlib.redirect_stdout(io.StringIO()):
                rc = update_agy.main(
                    [
                        "--gist",
                        "--env-file",
                        str(env_file),
                        "--input-json",
                        str(in_json),
                        "--log-file",
                        str(log_file),
                    ]
                )

            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            method, url, body = calls[0]
            self.assertEqual(method, "PATCH")
            self.assertEqual(url, f"https://api.github.com/gists/{FAKE_GIST_ID}")
            assert body is not None
            self.assertEqual(set(body["files"].keys()), {"agy.json"})
            written = json.loads(body["files"]["agy.json"]["content"])
            self.assertEqual(written["antigravity_gemini"]["display_pct"], "88%")
            self.assertEqual(written["antigravity_claude"]["display_pct"], "42%")
            # Log must never contain secret token
            log_text = log_file.read_text(encoding="utf-8")
            self.assertIn("OK: GEM=88%", log_text)
            self.assertNotIn(FAKE_GIST_TOKEN, log_text)

    def test_gist_mode_merges_agy_json_even_if_oauth_token_fails(self) -> None:
        patched: list[dict] = []
        agy_file = {
            "schema_version": 1,
            "antigravity_gemini": {
                "status": "ok",
                "remaining_pct": 93.7,
                "reset_at": "2026-12-26T15:30:27Z",
            },
            "antigravity_claude": {
                "status": "ok",
                "remaining_pct": 47.7,
                "reset_at": "2026-12-26T09:43:54Z",
            },
        }

        def fake_http(method: str, url: str, **kwargs):
            if method == "GET" and url == f"https://api.github.com/gists/{FAKE_GIST_ID}":
                return {
                    "files": {
                        "agy.json": {"content": json.dumps(agy_file)},
                    }
                }
            if method == "PATCH" and url == f"https://api.github.com/gists/{FAKE_GIST_ID}":
                patched.append(kwargs["json_body"])
                return {"id": FAKE_GIST_ID}
            if "cloudcode-pa.googleapis.com" in url:
                raise fetch_limits.ApiError("auth_error", "HTTP 401 인증 실패", 401)
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        env = {
            "GIST_ID": FAKE_GIST_ID,
            "GIST_TOKEN": FAKE_GIST_TOKEN,
            "AGY_ACCESS_TOKEN": "stale-401-token",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            fetch_limits, "http_json_request", side_effect=fake_http
        ), contextlib.redirect_stdout(io.StringIO()):
            rc = fetch_limits.main(["--gist"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(patched), 1)
        self.assertEqual(set(patched[0]["files"].keys()), {"usage.json"})
        written = json.loads(patched[0]["files"]["usage.json"]["content"])
        self.assertEqual(written["items"]["antigravity_gemini"]["status"], "ok")
        self.assertEqual(written["items"]["antigravity_gemini"]["ring_pct"], 94)
        self.assertEqual(written["items"]["antigravity_claude"]["status"], "ok")
        self.assertEqual(written["items"]["antigravity_claude"]["ring_pct"], 48)


if __name__ == "__main__":
    unittest.main(verbosity=2)
