#!/usr/bin/env python3
"""Fetch AI quota/rate limits for 4 managed providers and update Secret Gist usage.json.

Architecture (Public repository + Secret Gist only):
  - Code lives in a Public GitHub repo (no usage.json is committed to the repo).
  - Secret Gist holds separate files to avoid concurrent write conflicts:
      * muse.json  -> Written ONLY by Muse VM cron (via scripts/update_muse.py --gist)
      * agy.json   -> Written ONLY by local PC Task Scheduler (via scripts/update_agy.py --gist)
      * usage.json -> Written ONLY by GitHub Actions (5-provider merged JSON for KWGT)
  - On each run, --gist reads muse.json, agy.json, and previous usage.json from the Secret Gist,
    merges external pushes, and PATCHes ONLY usage.json back to the Gist.

Managed providers (queried by this script):
  1. codex              -> ChatGPT / Codex CLI (https://chatgpt.com/backend-api/wham/usage)
  2. claude_code        -> Claude Code OAuth   (https://api.anthropic.com/api/oauth/usage)
  3. antigravity_gemini -> Google Cloud Code Assist / Antigravity (Gemini pool)
  4. antigravity_claude -> Google Cloud Code Assist / Antigravity (Claude pool)

Preserved provider (never queried by this script):
  5. muse               -> Read from Gist muse.json (or previous usage.json items.muse)

Standard library only (Python 3.10+). No external pip dependencies required.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
KST = timezone(timedelta(hours=9), name="KST")
DEFAULT_TIMEOUT_SEC = 20

# Verified endpoints (official / real internal client endpoints — no guessed URLs)
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_DEFAULT_USER_AGENT = "codex-cli/0.1"

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_DEFAULT_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_OAUTH_BETA = "oauth-2025-04-20"
CLAUDE_DEFAULT_USER_AGENT = "claude-code/2.1.0"
CLAUDE_TOKEN_DEFAULT_USER_AGENT = "axios/1.8.4"

AGY_DEFAULT_BASE_URL = "https://cloudcode-pa.googleapis.com"
AGY_LOAD_CODE_ASSIST_PATH = "/v1internal:loadCodeAssist"
AGY_QUOTA_SUMMARY_PATH = "/v1internal:retrieveUserQuotaSummary"
AGY_AVAILABLE_MODELS_PATH = "/v1internal:fetchAvailableModels"
AGY_DEFAULT_USER_AGENT = "antigravity/1.0"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

# GitHub Secret Gist API
GITHUB_API_BASE = "https://api.github.com"
GIST_USAGE_FILENAME = "usage.json"
GIST_MUSE_FILENAME = "muse.json"
GIST_AGY_FILENAME = "agy.json"
GIST_ID_PATTERN = re.compile(r"[0-9a-fA-F]{20,40}")

MANAGED_KEYS = (
    "codex",
    "claude_code",
    "antigravity_gemini",
    "antigravity_claude",
)

PROVIDER_META: dict[str, tuple[str, str]] = {
    "codex": ("Codex", "CDX"),
    "claude_code": ("Claude Code", "CLD"),
    "antigravity_gemini": ("Antigravity Gemini", "GEM"),
    "antigravity_claude": ("Antigravity Claude", "AGC"),
    "muse": ("Muse", "MUS"),
}


class ApiError(Exception):
    """Sanitized API / configuration error that never exposes secret values."""

    def __init__(self, code: str, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def to_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_timestamp(value: Any, now: datetime | None = None) -> datetime | None:
    """Parse Unix epoch seconds/milliseconds or ISO-8601 strings into UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        # Handle millisecond epoch timestamps if encountered
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.isdigit():
            return parse_timestamp(int(raw), now=now)
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).replace(microsecond=0)
    return None


def format_kst_short(dt: datetime | None) -> str:
    """Format a UTC datetime as compact KST 'MM/DD HH:MM' for KWGT display."""
    if dt is None:
        return "--"
    return dt.astimezone(KST).strftime("%m/%d %H:%M")


def clamp_pct(value: float) -> float:
    return round(max(0.0, min(100.0, float(value))), 1)


def to_ring_pct(remaining_pct: float | None) -> int:
    if remaining_pct is None:
        return 0
    clamped = max(0.0, min(100.0, float(remaining_pct)))
    return int(clamped + 0.5)


def to_display_pct(remaining_pct: float | None) -> str:
    if remaining_pct is None:
        return "--"
    return f"{to_ring_pct(remaining_pct)}%"


def empty_window() -> dict[str, Any]:
    return {
        "remaining_pct": None,
        "used_pct": None,
        "reset_at": None,
        "reset_kst": "--",
    }


def build_window(
    *,
    remaining_pct: float | None = None,
    used_pct: float | None = None,
    reset_dt: datetime | None = None,
) -> dict[str, Any]:
    if remaining_pct is None and used_pct is not None:
        remaining_pct = clamp_pct(100.0 - float(used_pct))
    if used_pct is None and remaining_pct is not None:
        used_pct = clamp_pct(100.0 - float(remaining_pct))
    if remaining_pct is not None:
        remaining_pct = clamp_pct(remaining_pct)
    if used_pct is not None:
        used_pct = clamp_pct(used_pct)
    return {
        "remaining_pct": remaining_pct,
        "used_pct": used_pct,
        "reset_at": to_iso_utc(reset_dt),
        "reset_kst": format_kst_short(reset_dt),
    }


def make_unconfigured_item(key: str) -> dict[str, Any]:
    label, short_label = PROVIDER_META[key]
    return {
        "label": label,
        "short_label": short_label,
        "status": "unconfigured",
        "remaining_pct": None,
        "ring_pct": 0,
        "display_pct": "--",
        "reset_at": None,
        "reset_kst": "--",
        "updated_at": None,
        "updated_kst": "--",
        "bottleneck_window": None,
        "windows": {
            "session_5h": empty_window(),
            "weekly": empty_window(),
        },
        "error": None,
    }


def make_default_muse_item() -> dict[str, Any]:
    label, short_label = PROVIDER_META["muse"]
    return {
        "label": label,
        "short_label": short_label,
        "status": "waiting_push",
        "remaining_pct": None,
        "ring_pct": 0,
        "display_pct": "--",
        "reset_at": None,
        "reset_kst": "--",
        "updated_at": None,
        "updated_kst": "--",
        "windows": {
            "weekly": empty_window(),
        },
        "note": "Muse VM cron이 Secret Gist의 muse.json을 갱신하면 Actions가 5분마다 합쳐 반영합니다.",
        "error": None,
    }


def normalize_preserved_muse(existing_muse: Any) -> dict[str, Any]:
    """Preserve items.muse verbatim while filling derived KWGT display fields if omitted."""
    if not isinstance(existing_muse, dict):
        return make_default_muse_item()

    muse = copy.deepcopy(existing_muse)
    label, short_label = PROVIDER_META["muse"]
    muse.setdefault("label", label)
    muse.setdefault("short_label", short_label)
    muse.setdefault("error", None)

    rem = muse.get("remaining_pct")
    if isinstance(rem, (int, float)) and not isinstance(rem, bool):
        rem_clamped = clamp_pct(float(rem))
        muse["remaining_pct"] = rem_clamped
        muse["ring_pct"] = to_ring_pct(rem_clamped)
        muse["display_pct"] = to_display_pct(rem_clamped)
        if muse.get("status") in (None, "", "waiting_push", "unconfigured"):
            muse["status"] = "ok"
    else:
        muse.setdefault("remaining_pct", None)
        muse.setdefault("ring_pct", 0)
        muse.setdefault("display_pct", "--")
        muse.setdefault("status", "waiting_push")

    reset_dt = parse_timestamp(muse.get("reset_at"))
    if reset_dt is not None:
        muse["reset_at"] = to_iso_utc(reset_dt)
        muse["reset_kst"] = format_kst_short(reset_dt)
    else:
        muse.setdefault("reset_at", None)
        muse.setdefault("reset_kst", "--")

    updated_dt = parse_timestamp(muse.get("updated_at"))
    if updated_dt is not None:
        muse["updated_at"] = to_iso_utc(updated_dt)
        muse["updated_kst"] = format_kst_short(updated_dt)
    else:
        muse.setdefault("updated_at", None)
        muse.setdefault("updated_kst", "--")

    windows = muse.get("windows")
    if not isinstance(windows, dict):
        windows = {}
    if not isinstance(windows.get("weekly"), dict):
        windows["weekly"] = build_window(
            remaining_pct=muse["remaining_pct"],
            reset_dt=reset_dt,
        )
    muse["windows"] = windows
    return muse


def summarize_item_from_windows(
    key: str,
    windows: dict[str, dict[str, Any]],
    now: datetime,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a standardized provider item, picking the tightest active window as bottleneck."""
    label, short_label = PROVIDER_META[key]
    candidates: list[tuple[str, dict[str, Any]]] = []
    for win_name in ("session_5h", "weekly"):
        win = windows.get(win_name)
        if isinstance(win, dict) and isinstance(win.get("remaining_pct"), (int, float)):
            candidates.append((win_name, win))

    # Include any extra named windows only if neither primary window had numeric data
    if not candidates:
        for win_name, win in windows.items():
            if isinstance(win, dict) and isinstance(win.get("remaining_pct"), (int, float)):
                candidates.append((win_name, win))

    if candidates:
        # Lowest remaining_pct wins; tie-breaker prefers session_5h over weekly
        bottleneck_name, bottleneck = min(
            candidates,
            key=lambda pair: (float(pair[1]["remaining_pct"]), 0 if pair[0] == "session_5h" else 1),
        )
        remaining_pct = clamp_pct(float(bottleneck["remaining_pct"]))
        reset_at = bottleneck.get("reset_at")
        reset_kst = bottleneck.get("reset_kst") or "--"
    else:
        bottleneck_name = None
        remaining_pct = None
        reset_at = None
        reset_kst = "--"

    normalized_windows = {
        "session_5h": windows.get("session_5h") or empty_window(),
        "weekly": windows.get("weekly") or empty_window(),
    }
    for extra_win_key, extra_win_val in windows.items():
        if extra_win_key not in normalized_windows:
            normalized_windows[extra_win_key] = extra_win_val

    item: dict[str, Any] = {
        "label": label,
        "short_label": short_label,
        "status": "ok" if remaining_pct is not None else "error",
        "remaining_pct": remaining_pct,
        "ring_pct": to_ring_pct(remaining_pct),
        "display_pct": to_display_pct(remaining_pct),
        "reset_at": reset_at,
        "reset_kst": reset_kst,
        "updated_at": to_iso_utc(now),
        "updated_kst": format_kst_short(now),
        "bottleneck_window": bottleneck_name,
        "windows": normalized_windows,
        "error": None if remaining_pct is not None else {
            "code": "parse_error",
            "message": "응답에서 남은 한도(%) 필드를 찾지 못했습니다.",
            "at": to_iso_utc(now),
        },
    }
    if extra_fields:
        item.update(extra_fields)
    return item


def build_error_or_stale_item(
    key: str,
    err: ApiError,
    previous_item: Any,
    now: datetime,
    preserve_stale: bool = True,
) -> dict[str, Any]:
    """Preserve last known numeric values as 'stale' on transient error when possible."""
    error_obj = {
        "code": err.code,
        "message": err.message,
        "at": to_iso_utc(now),
    }
    if (
        preserve_stale
        and isinstance(previous_item, dict)
        and isinstance(previous_item.get("remaining_pct"), (int, float))
        and not isinstance(previous_item.get("remaining_pct"), bool)
    ):
        stale = copy.deepcopy(previous_item)
        stale["status"] = "stale"
        stale["error"] = error_obj
        return stale

    item = make_unconfigured_item(key)
    item["status"] = "error"
    item["error"] = error_obj
    return item


def http_json_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    form_body: dict[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Perform an HTTP request and parse JSON response with sanitized error reporting."""
    req_headers = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        detail = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
            parsed_err = json.loads(err_body)
            if isinstance(parsed_err, dict):
                err_inner = parsed_err.get("error")
                if isinstance(err_inner, dict):
                    detail = str(err_inner.get("message") or err_inner.get("status") or "")
                elif isinstance(err_inner, str):
                    detail = err_inner
                elif isinstance(parsed_err.get("error_description"), str):
                    detail = parsed_err["error_description"]
        except Exception:
            detail = ""
        detail = detail.strip()[:160]
        suffix = f": {detail}" if detail else ""
        if status in (401, 403):
            raise ApiError("auth_error", f"HTTP {status} 인증 실패(토큰 만료 또는 권한 부족){suffix}", status) from exc
        if status == 429:
            raise ApiError("rate_limited", f"HTTP 429 요청 한도 초과{suffix}", status) from exc
        if status >= 500:
            raise ApiError("server_error", f"HTTP {status} 서버 일시 오류{suffix}", status) from exc
        raise ApiError("http_error", f"HTTP {status} 요청 오류{suffix}", status) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise ApiError("network_error", f"네트워크 연결 실패 ({type(reason).__name__})") from exc
    except TimeoutError as exc:
        raise ApiError("network_error", "요청 시간 초과(timeout)") from exc

    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        raise ApiError("parse_error", "응답 JSON 파싱 실패") from exc
    if not isinstance(payload, dict):
        raise ApiError("parse_error", f"예상치 못한 JSON 루트 타입 ({type(payload).__name__})")
    return payload


# ---------------------------------------------------------------------------
# 1. Codex (ChatGPT / Codex CLI)
# ---------------------------------------------------------------------------

def refresh_codex_token(
    refresh_token: str,
    client_id: str,
    rotated_secrets: dict[str, str],
) -> str:
    payload = http_json_request(
        "POST",
        CODEX_TOKEN_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": CODEX_DEFAULT_USER_AGENT,
        },
        json_body={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise ApiError("auth_error", "Codex 토큰 갱신 응답에 access_token이 없습니다.")
    rotated_secrets["CODEX_ACCESS_TOKEN"] = access_token.strip()
    new_refresh = payload.get("refresh_token")
    if isinstance(new_refresh, str) and new_refresh.strip():
        rotated_secrets["CODEX_REFRESH_TOKEN"] = new_refresh.strip()
    return access_token.strip()


def parse_codex_usage(payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    rate_limit = payload.get("rate_limit")
    if not isinstance(rate_limit, dict):
        raise ApiError("parse_error", "Codex 응답에 rate_limit 객체가 없습니다.")

    def parse_codex_win(win: Any) -> dict[str, Any]:
        if not isinstance(win, dict):
            return empty_window()
        used = win.get("used_percent")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            return empty_window()
        reset_dt = parse_timestamp(win.get("reset_at"), now=now)
        if reset_dt is None and isinstance(win.get("reset_after_seconds"), (int, float)):
            reset_dt = now + timedelta(seconds=float(win["reset_after_seconds"]))
        return build_window(used_pct=float(used), reset_dt=reset_dt)

    windows = {
        "session_5h": parse_codex_win(rate_limit.get("primary_window")),
        "weekly": parse_codex_win(rate_limit.get("secondary_window")),
    }
    return summarize_item_from_windows("codex", windows, now)


def fetch_codex(
    env: dict[str, str],
    now: datetime,
    rotated_secrets: dict[str, str],
) -> dict[str, Any] | None:
    access_token = env.get("CODEX_ACCESS_TOKEN", "").strip()
    refresh_token = env.get("CODEX_REFRESH_TOKEN", "").strip()
    account_id = env.get("CODEX_ACCOUNT_ID", "").strip()
    client_id = env.get("CODEX_OAUTH_CLIENT_ID", "").strip() or CODEX_DEFAULT_CLIENT_ID

    if not access_token and not refresh_token:
        return None

    def call_usage(token: str) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": CODEX_DEFAULT_USER_AGENT,
        }
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        return http_json_request("GET", CODEX_USAGE_URL, headers=headers)

    if not access_token:
        access_token = refresh_codex_token(refresh_token, client_id, rotated_secrets)

    try:
        payload = call_usage(access_token)
    except ApiError as exc:
        if exc.status_code == 401 and refresh_token:
            access_token = refresh_codex_token(refresh_token, client_id, rotated_secrets)
            payload = call_usage(access_token)
        else:
            raise

    return parse_codex_usage(payload, now)


# ---------------------------------------------------------------------------
# 2. Claude Code (Anthropic OAuth)
# ---------------------------------------------------------------------------

def refresh_claude_token(
    refresh_token: str,
    client_id: str,
    rotated_secrets: dict[str, str],
    user_agent: str = CLAUDE_TOKEN_DEFAULT_USER_AGENT,
) -> str:
    payload = http_json_request(
        "POST",
        CLAUDE_TOKEN_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": user_agent,
        },
        json_body={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
        },
    )
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise ApiError("auth_error", "Claude OAuth 토큰 갱신 응답에 access_token이 없습니다.")
    rotated_secrets["CLAUDE_OAUTH_ACCESS_TOKEN"] = access_token.strip()
    new_refresh = payload.get("refresh_token")
    if isinstance(new_refresh, str) and new_refresh.strip():
        rotated_secrets["CLAUDE_OAUTH_REFRESH_TOKEN"] = new_refresh.strip()
    return access_token.strip()


def parse_claude_usage(payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    def parse_claude_win(win: Any) -> dict[str, Any]:
        if not isinstance(win, dict):
            return empty_window()
        util = win.get("utilization")
        if not isinstance(util, (int, float)) or isinstance(util, bool):
            return empty_window()
        reset_dt = parse_timestamp(win.get("resets_at"), now=now)
        return build_window(used_pct=float(util), reset_dt=reset_dt)

    windows: dict[str, dict[str, Any]] = {
        "session_5h": parse_claude_win(payload.get("five_hour")),
        "weekly": parse_claude_win(payload.get("seven_day")),
    }
    for opt_src, opt_dst in (
        ("seven_day_sonnet", "weekly_sonnet"),
        ("seven_day_opus", "weekly_opus"),
    ):
        parsed_opt = parse_claude_win(payload.get(opt_src))
        if parsed_opt["remaining_pct"] is not None:
            windows[opt_dst] = parsed_opt

    if windows["session_5h"]["remaining_pct"] is None and windows["weekly"]["remaining_pct"] is None:
        raise ApiError("parse_error", "Claude 응답에 five_hour/seven_day utilization 값이 없습니다.")

    return summarize_item_from_windows("claude_code", windows, now)


def fetch_claude_code(
    env: dict[str, str],
    now: datetime,
    rotated_secrets: dict[str, str],
) -> dict[str, Any] | None:
    access_token = env.get("CLAUDE_OAUTH_ACCESS_TOKEN", "").strip()
    refresh_token = env.get("CLAUDE_OAUTH_REFRESH_TOKEN", "").strip()
    client_id = env.get("CLAUDE_OAUTH_CLIENT_ID", "").strip() or CLAUDE_DEFAULT_CLIENT_ID
    user_agent = env.get("CLAUDE_CODE_USER_AGENT", "").strip() or CLAUDE_DEFAULT_USER_AGENT
    token_user_agent = (
        env.get("CLAUDE_TOKEN_USER_AGENT", "").strip() or CLAUDE_TOKEN_DEFAULT_USER_AGENT
    )

    if not access_token and not refresh_token:
        return None

    def call_usage(token: str) -> dict[str, Any]:
        return http_json_request(
            "GET",
            CLAUDE_USAGE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": CLAUDE_OAUTH_BETA,
                "User-Agent": user_agent,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

    if not access_token:
        access_token = refresh_claude_token(refresh_token, client_id, rotated_secrets, token_user_agent)

    try:
        payload = call_usage(access_token)
    except ApiError as exc:
        if exc.status_code == 401 and refresh_token:
            access_token = refresh_claude_token(refresh_token, client_id, rotated_secrets, token_user_agent)
            payload = call_usage(access_token)
        else:
            raise

    return parse_claude_usage(payload, now)


# ---------------------------------------------------------------------------
# 3 & 4. Antigravity (agy) — Gemini & Claude pools via Cloud Code Assist API
# ---------------------------------------------------------------------------

def refresh_antigravity_token(
    refresh_token: str,
    client_id: str,
    client_secret: str,
    rotated_secrets: dict[str, str],
) -> str:
    if not client_id or not client_secret:
        raise ApiError(
            "config_error",
            "AGY_REFRESH_TOKEN을 사용하려면 AGY_OAUTH_CLIENT_ID와 AGY_OAUTH_CLIENT_SECRET이 함께 필요합니다.",
        )
    payload = http_json_request(
        "POST",
        GOOGLE_TOKEN_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": AGY_DEFAULT_USER_AGENT,
        },
        form_body={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise ApiError("auth_error", "Google OAuth 토큰 갱신 응답에 access_token이 없습니다.")
    rotated_secrets["AGY_ACCESS_TOKEN"] = access_token.strip()
    new_refresh = payload.get("refresh_token")
    if isinstance(new_refresh, str) and new_refresh.strip():
        rotated_secrets["AGY_REFRESH_TOKEN"] = new_refresh.strip()
    return access_token.strip()


def _fraction_to_remaining_pct(quota_obj: dict[str, Any]) -> float | None:
    """Convert remainingFraction / remaining_fraction (0.0..1.0) to 0..100."""
    frac = quota_obj.get("remainingFraction")
    if frac is None:
        frac = quota_obj.get("remaining_fraction")
    if isinstance(frac, (int, float)) and not isinstance(frac, bool):
        val = float(frac)
        return clamp_pct(val * 100.0 if val <= 1.0 else val)
    if quota_obj.get("isExhausted") is True or quota_obj.get("is_exhausted") is True:
        return 0.0
    return None


def _classify_agy_family(text: str) -> str | None:
    lowered = text.lower()
    if "gemini" in lowered:
        return "antigravity_gemini"
    if "claude" in lowered or "anthropic" in lowered or "3p" in lowered:
        return "antigravity_claude"
    return None


def _classify_agy_window(bucket: dict[str, Any]) -> str:
    probe = " ".join(
        str(bucket.get(field) or "")
        for field in ("window", "bucketId", "id", "displayName", "name")
    ).lower()
    if "5h" in probe or "five" in probe or "hour" in probe or "session" in probe:
        return "session_5h"
    if "week" in probe or "7d" in probe or "seven" in probe:
        return "weekly"
    return "session_5h"


def parse_agy_quota_summary(
    payload: dict[str, Any],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """Parse Cloud Code retrieveUserQuotaSummary or `agy usage --json` grouped response."""
    groups = payload.get("groups")
    if not isinstance(groups, list):
        cmd = payload.get("command")
        if isinstance(cmd, dict) and isinstance(cmd.get("data"), dict):
            groups = cmd["data"].get("groups")
    if not isinstance(groups, list) or not groups:
        return {}

    grouped_windows: dict[str, dict[str, dict[str, Any]]] = {
        "antigravity_gemini": {},
        "antigravity_claude": {},
    }
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = group.get("displayName") or group.get("name") or ""
        group_hint = f"{group_name} {group.get('description', '')}"
        family = _classify_agy_family(group_hint)
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bucket_id = bucket.get("bucketId") or bucket.get("id") or ""
            bucket_name = bucket.get("displayName") or bucket.get("name") or ""
            bucket_family = family or _classify_agy_family(f"{bucket_id} {bucket_name}")
            if bucket_family not in grouped_windows:
                continue
            rem_pct = _fraction_to_remaining_pct(bucket)
            raw_reset = bucket.get("resetTime") or bucket.get("reset_time")
            if rem_pct is None and raw_reset is not None:
                # Protobuf omits zero remaining_fraction when a bucket is exhausted with a reset timestamp
                rem_pct = 0.0
            if rem_pct is None:
                continue
            reset_dt = parse_timestamp(raw_reset, now=now)
            win_key = _classify_agy_window(bucket)
            existing = grouped_windows[bucket_family].get(win_key)
            candidate = build_window(remaining_pct=rem_pct, reset_dt=reset_dt)
            if existing is None or candidate["remaining_pct"] < existing["remaining_pct"]:
                grouped_windows[bucket_family][win_key] = candidate

    results: dict[str, dict[str, Any]] = {}
    for key in ("antigravity_gemini", "antigravity_claude"):
        if grouped_windows[key]:
            results[key] = summarize_item_from_windows(key, grouped_windows[key], now)
    return results


def parse_agy_available_models(
    payload: dict[str, Any],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """Parse v1internal:fetchAvailableModels response into Gemini and Claude pools."""
    models = payload.get("models")
    if not isinstance(models, dict) or not models:
        return {}

    buckets: dict[str, list[tuple[float, datetime | None]]] = {
        "antigravity_gemini": [],
        "antigravity_claude": [],
    }
    for model_id, model_info in models.items():
        if not isinstance(model_info, dict):
            continue
        display_name = str(model_info.get("displayName") or "")
        family = _classify_agy_family(f"{model_id} {display_name}")
        if family not in buckets:
            continue
        quota_info = model_info.get("quotaInfo")
        if not isinstance(quota_info, dict):
            continue
        rem_pct = _fraction_to_remaining_pct(quota_info)
        if rem_pct is None:
            continue
        reset_dt = parse_timestamp(quota_info.get("resetTime"), now=now)
        buckets[family].append((rem_pct, reset_dt))

    results: dict[str, dict[str, Any]] = {}
    for key in ("antigravity_gemini", "antigravity_claude"):
        entries = buckets[key]
        if not entries:
            continue
        # Use conservative minimum remaining % across models in the family
        min_rem, best_reset = min(
            entries,
            key=lambda pair: (pair[0], pair[1] or datetime.max.replace(tzinfo=timezone.utc)),
        )
        windows = {
            "session_5h": build_window(remaining_pct=min_rem, reset_dt=best_reset),
            "weekly": empty_window(),
        }
        results[key] = summarize_item_from_windows(key, windows, now)
    return results


def fetch_antigravity_both(
    env: dict[str, str],
    now: datetime,
    rotated_secrets: dict[str, str],
) -> dict[str, dict[str, Any]] | None:
    """Fetch both Antigravity Gemini and Claude quotas using a single OAuth session."""
    access_token = env.get("AGY_ACCESS_TOKEN", "").strip()
    refresh_token = env.get("AGY_REFRESH_TOKEN", "").strip()
    client_id = env.get("AGY_OAUTH_CLIENT_ID", "").strip()
    client_secret = env.get("AGY_OAUTH_CLIENT_SECRET", "").strip()
    explicit_project = env.get("AGY_PROJECT_ID", "").strip()
    base_url = (env.get("AGY_CLOUDCODE_BASE_URL", "").strip() or AGY_DEFAULT_BASE_URL).rstrip("/")
    user_agent = env.get("AGY_USER_AGENT", "").strip() or AGY_DEFAULT_USER_AGENT

    if not access_token and not refresh_token:
        return None

    def make_headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": user_agent,
        }

    def query_with_token(token: str) -> dict[str, dict[str, Any]]:
        headers = make_headers(token)
        project_id = explicit_project

        # Step 1: Discover companion project via loadCodeAssist if not explicitly supplied
        if not project_id:
            try:
                load_resp = http_json_request(
                    "POST",
                    f"{base_url}{AGY_LOAD_CODE_ASSIST_PATH}",
                    headers=headers,
                    json_body={
                        "cloudaicompanionProject": None,
                        "metadata": {
                            "ideType": "ANTIGRAVITY",
                            "platform": "PLATFORM_UNSPECIFIED",
                            "pluginType": "GEMINI",
                        },
                    },
                )
                discovered = load_resp.get("cloudaicompanionProject")
                if isinstance(discovered, str) and discovered.strip():
                    project_id = discovered.strip()
            except ApiError as exc:
                if exc.status_code == 401:
                    raise
                # Non-401 loadCodeAssist failure: proceed without explicit project field

        req_body: dict[str, Any] = {"project": project_id} if project_id else {}

        # Step 2: Prefer grouped quota summary endpoint (5h + weekly buckets)
        summary_err: ApiError | None = None
        try:
            summary_resp = http_json_request(
                "POST",
                f"{base_url}{AGY_QUOTA_SUMMARY_PATH}",
                headers=headers,
                json_body=req_body,
            )
            parsed_summary = parse_agy_quota_summary(summary_resp, now)
            if parsed_summary:
                return parsed_summary
        except ApiError as exc:
            if exc.status_code == 401:
                raise
            summary_err = exc

        # Step 3: Fallback to per-model quota endpoint (fetchAvailableModels)
        try:
            models_resp = http_json_request(
                "POST",
                f"{base_url}{AGY_AVAILABLE_MODELS_PATH}",
                headers=headers,
                json_body=req_body,
            )
        except ApiError:
            if summary_err is not None:
                raise summary_err
            raise

        parsed_models = parse_agy_available_models(models_resp, now)
        if not parsed_models:
            raise ApiError("parse_error", "Antigravity 응답에서 Gemini/Claude 한도 정보를 찾지 못했습니다.")
        return parsed_models

    if not access_token:
        access_token = refresh_antigravity_token(refresh_token, client_id, client_secret, rotated_secrets)

    try:
        return query_with_token(access_token)
    except ApiError as exc:
        if exc.status_code == 401 and refresh_token:
            access_token = refresh_antigravity_token(refresh_token, client_id, client_secret, rotated_secrets)
            return query_with_token(access_token)
        raise


# ---------------------------------------------------------------------------
# Secret Gist Helpers (Public repo + Secret Gist architecture)
# ---------------------------------------------------------------------------

def dump_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def parse_json_object(text: str | None) -> dict[str, Any]:
    """Parse JSON text safely; return empty dict if missing, invalid, or non-object."""
    if not isinstance(text, str) or not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def extract_muse_item(data: dict[str, Any]) -> dict[str, Any] | None:
    """Extract a muse item object from full usage.json or standalone muse.json."""
    if not isinstance(data, dict) or not data:
        return None
    items = data.get("items")
    if isinstance(items, dict) and isinstance(items.get("muse"), dict):
        return items["muse"]
    if isinstance(data.get("muse"), dict):
        return data["muse"]
    if any(key in data for key in ("remaining_pct", "status", "label")):
        return data
    return None


def _has_numeric_remaining(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and isinstance(item.get("remaining_pct"), (int, float))
        and not isinstance(item.get("remaining_pct"), bool)
    )


def normalize_preserved_agy_item(key: str, existing_item: Any) -> dict[str, Any]:
    """Normalize an Antigravity item pushed via agy.json while filling derived KWGT fields."""
    if not isinstance(existing_item, dict):
        return make_unconfigured_item(key)

    item = copy.deepcopy(existing_item)
    label, short_label = PROVIDER_META[key]
    item.setdefault("label", label)
    item.setdefault("short_label", short_label)
    item.setdefault("error", None)
    item.setdefault("bottleneck_window", None)

    rem = item.get("remaining_pct")
    if isinstance(rem, (int, float)) and not isinstance(rem, bool):
        rem_clamped = clamp_pct(float(rem))
        item["remaining_pct"] = rem_clamped
        item["ring_pct"] = to_ring_pct(rem_clamped)
        item["display_pct"] = to_display_pct(rem_clamped)
        if item.get("status") in (None, "", "waiting_push", "unconfigured"):
            item["status"] = "ok"
    else:
        item.setdefault("remaining_pct", None)
        item.setdefault("ring_pct", 0)
        item.setdefault("display_pct", "--")
        item.setdefault("status", "unconfigured")

    reset_dt = parse_timestamp(item.get("reset_at"))
    if reset_dt is not None:
        item["reset_at"] = to_iso_utc(reset_dt)
        item["reset_kst"] = format_kst_short(reset_dt)
    else:
        item.setdefault("reset_at", None)
        item.setdefault("reset_kst", "--")

    updated_dt = parse_timestamp(item.get("updated_at"))
    if updated_dt is not None:
        item["updated_at"] = to_iso_utc(updated_dt)
        item["updated_kst"] = format_kst_short(updated_dt)
    else:
        item.setdefault("updated_at", None)
        item.setdefault("updated_kst", "--")

    raw_windows = item.get("windows")
    windows = raw_windows if isinstance(raw_windows, dict) else {}
    windows.setdefault("session_5h", empty_window())
    windows.setdefault("weekly", empty_window())
    item["windows"] = windows
    return item


def extract_agy_items(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract antigravity_gemini / antigravity_claude items from agy.json or usage.json."""
    if not isinstance(data, dict) or not data:
        return {}
    container = data.get("items") if isinstance(data.get("items"), dict) else data
    result: dict[str, dict[str, Any]] = {}
    for key in ("antigravity_gemini", "antigravity_claude"):
        raw_item = container.get(key)
        if isinstance(raw_item, dict) and (_has_numeric_remaining(raw_item) or raw_item.get("status") == "ok"):
            result[key] = normalize_preserved_agy_item(key, raw_item)
    return result


def get_gist_config(env: dict[str, str]) -> tuple[str, str] | None:
    """Return validated (gist_id, gist_token) or None if either secret is unset."""
    gist_id = env.get("GIST_ID", "").strip()
    gist_token = env.get("GIST_TOKEN", "").strip()
    if not gist_id or not gist_token:
        return None
    if not GIST_ID_PATTERN.fullmatch(gist_id):
        raise ApiError("config_error", "GIST_ID 형식이 올바르지 않습니다 (16진수 20~40자).")
    return gist_id, gist_token


def gist_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ai-limit-board",
    }


def gist_read_files(gist_id: str, token: str) -> dict[str, str]:
    """Fetch filenames -> content map from a GitHub Secret Gist."""
    payload = http_json_request(
        "GET",
        f"{GITHUB_API_BASE}/gists/{gist_id}",
        headers=gist_headers(token),
    )
    raw_files = payload.get("files")
    if not isinstance(raw_files, dict):
        raise ApiError("gist_error", "Gist 응답에 files 객체가 없습니다.")
    files: dict[str, str] = {}
    for name, meta in raw_files.items():
        if not isinstance(meta, dict):
            continue
        if meta.get("truncated") is True:
            raise ApiError("gist_error", "Gist 파일이 너무 큽니다(truncated).")
        content = meta.get("content")
        if isinstance(content, str):
            files[str(name)] = content
    return files


def gist_patch_file(gist_id: str, token: str, filename: str, content: str) -> None:
    """PATCH strictly a single file inside the Secret Gist so other files remain untouched."""
    http_json_request(
        "PATCH",
        f"{GITHUB_API_BASE}/gists/{gist_id}",
        headers=gist_headers(token),
        json_body={"files": {filename: {"content": content}}},
    )


# ---------------------------------------------------------------------------
# Orchestration & Safe usage.json Merge
# ---------------------------------------------------------------------------

def load_existing_usage(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return parse_json_object(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def build_usage_document(
    existing_doc: dict[str, Any],
    managed_items: dict[str, dict[str, Any]],
    now: datetime,
    source: str = "github-actions",
    muse_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    existing_items = existing_doc.get("items") if isinstance(existing_doc.get("items"), dict) else {}
    raw_muse = muse_override if isinstance(muse_override, dict) else existing_items.get("muse")
    preserved_muse = normalize_preserved_muse(raw_muse)

    items: dict[str, Any] = {}
    for key in MANAGED_KEYS:
        items[key] = managed_items.get(key) or make_unconfigured_item(key)
    items["muse"] = preserved_muse

    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": to_iso_utc(now),
        "updated_kst": format_kst_short(now),
        "source": source,
        "items": items,
    }


def collect_all_managed(
    env: dict[str, str],
    existing_doc: dict[str, Any],
    now: datetime,
    preserve_stale: bool = True,
    agy_override: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Query all 4 managed providers with full error isolation."""
    existing_items = existing_doc.get("items") if isinstance(existing_doc.get("items"), dict) else {}
    pushed_agy = agy_override if isinstance(agy_override, dict) else {}
    managed: dict[str, dict[str, Any]] = {}
    rotated_secrets: dict[str, str] = {}

    # 1. Codex
    try:
        res = fetch_codex(env, now, rotated_secrets)
        managed["codex"] = res if res is not None else make_unconfigured_item("codex")
    except ApiError as exc:
        managed["codex"] = build_error_or_stale_item("codex", exc, existing_items.get("codex"), now, preserve_stale)
    except Exception as exc:
        err = ApiError("unexpected_error", f"예상치 못한 오류 ({type(exc).__name__})")
        managed["codex"] = build_error_or_stale_item("codex", err, existing_items.get("codex"), now, preserve_stale)

    # 2. Claude Code
    try:
        res = fetch_claude_code(env, now, rotated_secrets)
        managed["claude_code"] = res if res is not None else make_unconfigured_item("claude_code")
    except ApiError as exc:
        managed["claude_code"] = build_error_or_stale_item(
            "claude_code", exc, existing_items.get("claude_code"), now, preserve_stale
        )
    except Exception as exc:
        err = ApiError("unexpected_error", f"예상치 못한 오류 ({type(exc).__name__})")
        managed["claude_code"] = build_error_or_stale_item(
            "claude_code", err, existing_items.get("claude_code"), now, preserve_stale
        )

    # 3 & 4. Antigravity (Gemini + Claude) — OAuth API or pushed agy.json merge
    try:
        agy_map = fetch_antigravity_both(env, now, rotated_secrets)
        if agy_map is None:
            for key in ("antigravity_gemini", "antigravity_claude"):
                if key in pushed_agy:
                    managed[key] = normalize_preserved_agy_item(key, pushed_agy[key])
                elif _has_numeric_remaining(existing_items.get(key)):
                    managed[key] = normalize_preserved_agy_item(key, existing_items[key])
                else:
                    managed[key] = make_unconfigured_item(key)
        else:
            for key in ("antigravity_gemini", "antigravity_claude"):
                if key in agy_map:
                    managed[key] = agy_map[key]
                elif key in pushed_agy:
                    managed[key] = normalize_preserved_agy_item(key, pushed_agy[key])
                else:
                    missing_err = ApiError("parse_error", f"Antigravity 응답에 {key} 버킷이 포함되지 않았습니다.")
                    managed[key] = build_error_or_stale_item(
                        key, missing_err, existing_items.get(key), now, preserve_stale
                    )
    except ApiError as exc:
        for key in ("antigravity_gemini", "antigravity_claude"):
            if key in pushed_agy:
                managed[key] = normalize_preserved_agy_item(key, pushed_agy[key])
            else:
                managed[key] = build_error_or_stale_item(key, exc, existing_items.get(key), now, preserve_stale)
    except Exception as exc:
        err = ApiError("unexpected_error", f"예상치 못한 오류 ({type(exc).__name__})")
        for key in ("antigravity_gemini", "antigravity_claude"):
            if key in pushed_agy:
                managed[key] = normalize_preserved_agy_item(key, pushed_agy[key])
            else:
                managed[key] = build_error_or_stale_item(key, err, existing_items.get(key), now, preserve_stale)

    return managed, rotated_secrets


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(dump_json(data), encoding="utf-8")
    tmp_path.replace(path)


def print_summary(
    doc: dict[str, Any],
    rotated_keys: list[str],
    *,
    redact: bool = False,
) -> None:
    if redact:
        print("[ai-limit-board] summary (redacted for public Actions log)")
    else:
        print(f"[ai-limit-board] updated_kst={doc.get('updated_kst')} (UTC {doc.get('updated_at')})")
    items = doc.get("items", {})
    for key in (*MANAGED_KEYS, "muse"):
        item = items.get(key, {})
        status = item.get("status", "unknown")
        err = item.get("error")
        if redact:
            err_note = f" err={err.get('code')}" if isinstance(err, dict) else ""
            print(f"  - {key:20s}: status={status}{err_note}")
        else:
            disp = item.get("display_pct", "--")
            reset_kst = item.get("reset_kst", "--")
            err_note = f" | err={err.get('code')}: {err.get('message')}" if isinstance(err, dict) else ""
            print(f"  - {key:20s}: status={status:12s} rem={disp:>4s} reset_kst={reset_kst}{err_note}")
    if rotated_keys:
        # Print ONLY key names, NEVER secret values!
        print(f"[ai-limit-board] rotated_secrets_keys={', '.join(sorted(rotated_keys))}")


def _emit_actions_masks(rotated_secrets: dict[str, str], env: dict[str, str]) -> None:
    if env.get("GITHUB_ACTIONS") != "true":
        return
    for val in rotated_secrets.values():
        if isinstance(val, str) and val:
            print(f"::add-mask::{val}")


def _write_rotated_secrets(path: Path | None, rotated_secrets: dict[str, str]) -> None:
    if path is None or not rotated_secrets:
        return
    write_json_atomic(path, rotated_secrets)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="AI 4종 한도를 조회해 Secret Gist(usage.json) 또는 로컬 파일을 안전하게 갱신합니다."
    )
    parser.add_argument(
        "--gist",
        action="store_true",
        help="Secret Gist 모드: GIST_ID/GIST_TOKEN으로 muse.json과 usage.json을 읽고 usage.json만 PATCH합니다.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("usage.json"),
        help="로컬 모드에서 읽고 쓸 usage.json 경로 (기본값: usage.json)",
    )
    parser.add_argument(
        "--muse-file",
        type=Path,
        default=None,
        help="로컬 모드에서 병합할 muse.json 경로 (선택)",
    )
    parser.add_argument(
        "--agy-file",
        type=Path,
        default=None,
        help="로컬 모드에서 병합할 agy.json 경로 (선택)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="파일/Gist에 쓰지 않고 조회/파싱 결과 요약만 출력합니다.",
    )
    parser.add_argument(
        "--redact-log",
        action="store_true",
        help="공개 Actions 로그 보호를 위해 남은 %%·리셋 시각·에러 상세 메시지를 숨기고 상태 코드만 출력합니다.",
    )
    parser.add_argument(
        "--no-preserve-stale",
        action="store_true",
        help="조회 오류 시 직전 정상 값 유지(stale)를 끄고 즉시 error/--로 표시합니다.",
    )
    parser.add_argument(
        "--source",
        default=os.environ.get("USAGE_SOURCE", "github-actions"),
        help="usage.json의 source 필드에 기록할 문자열",
    )
    parser.add_argument(
        "--rotated-secrets-out",
        type=Path,
        default=None,
        help="갱신(로테이션)된 토큰이 있으면 시크릿 업데이트용 임시 JSON 파일로 저장 (로그 출력 금지)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    env = dict(os.environ)
    now = utc_now()
    redact = args.redact_log or env.get("GITHUB_ACTIONS") == "true"

    if args.gist:
        try:
            gist_cfg = get_gist_config(env)
        except ApiError as exc:
            print(f"::error::{exc.message}")
            return 1
        if gist_cfg is None:
            print("::warning::GIST_ID / GIST_TOKEN 시크릿이 없어 Secret Gist를 갱신하지 않습니다.")
            return 0
        gist_id, gist_token = gist_cfg

        try:
            files = gist_read_files(gist_id, gist_token)
        except ApiError as exc:
            print(f"::error::Secret Gist 읽기 실패 ({exc.code})")
            return 1

        existing_doc = parse_json_object(files.get(GIST_USAGE_FILENAME))
        muse_item = extract_muse_item(parse_json_object(files.get(GIST_MUSE_FILENAME)))
        agy_items = extract_agy_items(parse_json_object(files.get(GIST_AGY_FILENAME)))

        managed_items, rotated_secrets = collect_all_managed(
            env=env,
            existing_doc=existing_doc,
            now=now,
            preserve_stale=not args.no_preserve_stale,
            agy_override=agy_items,
        )
        _emit_actions_masks(rotated_secrets, env)
        if not args.dry_run:
            _write_rotated_secrets(args.rotated_secrets_out, rotated_secrets)

        doc = build_usage_document(
            existing_doc,
            managed_items,
            now,
            source=args.source,
            muse_override=muse_item,
        )
        print_summary(doc, list(rotated_secrets.keys()), redact=redact)

        if args.dry_run:
            return 0

        try:
            gist_patch_file(gist_id, gist_token, GIST_USAGE_FILENAME, dump_json(doc))
        except ApiError as exc:
            print(f"::error::Secret Gist 쓰기 실패 ({exc.code})")
            return 1

        print(f"[gist] {GIST_USAGE_FILENAME} 업데이트 완료")
        return 0

    existing_doc = load_existing_usage(args.output)
    muse_override = (
        extract_muse_item(load_existing_usage(args.muse_file))
        if args.muse_file is not None and args.muse_file.exists()
        else None
    )
    agy_override = (
        extract_agy_items(load_existing_usage(args.agy_file))
        if args.agy_file is not None and args.agy_file.exists()
        else None
    )
    managed_items, rotated_secrets = collect_all_managed(
        env=env,
        existing_doc=existing_doc,
        now=now,
        preserve_stale=not args.no_preserve_stale,
        agy_override=agy_override,
    )
    _emit_actions_masks(rotated_secrets, env)

    doc = build_usage_document(
        existing_doc,
        managed_items,
        now,
        source=args.source,
        muse_override=muse_override,
    )
    print_summary(doc, list(rotated_secrets.keys()), redact=redact)

    if not args.dry_run:
        _write_rotated_secrets(args.rotated_secrets_out, rotated_secrets)
        write_json_atomic(args.output, doc)

    return 0


if __name__ == "__main__":
    sys.exit(main())
