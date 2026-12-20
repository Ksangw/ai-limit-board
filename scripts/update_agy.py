#!/usr/bin/env python3
"""Fetch Antigravity (Gemini + Claude) limits via official `agy usage --json`
and update ONLY `agy.json` in a Secret Gist (or a local `agy.json` file).

Designed for Windows Task Scheduler (or Linux/macOS cron) every 5 minutes so
no OAuth client secret extraction or 1-hour access-token management is needed.

Examples:
  python scripts/update_agy.py --dry-run
  GIST_ID=... GIST_TOKEN=... python scripts/update_agy.py --gist
  pythonw scripts/update_agy.py --gist --env-file "%USERPROFILE%\\.config\\ai-limit-board\\gist.conf"

Standard library only (Python 3.10+). Tokens are never printed to logs or stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

# Allow running directly as `python scripts/update_agy.py`
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_limits  # noqa: E402


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE config file without executing shell code."""
    loaded: dict[str, str] = {}
    if not path.exists():
        raise FileNotFoundError(f"설정 파일을 찾을 수 없습니다: {path}")
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            loaded[key] = val
    return loaded


def resolve_agy_bin(explicit: str | None, env: dict[str, str]) -> str:
    """Locate the official `agy` CLI executable even under minimal Task Scheduler PATH."""
    candidates: list[str] = []
    if explicit and explicit.strip():
        candidates.append(explicit.strip())
    env_bin = env.get("AGY_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    found = shutil.which("agy")
    if found:
        candidates.append(found)
    local_app_data = env.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        win_default = Path(local_app_data) / "agy" / "bin" / "agy.exe"
        if win_default.exists():
            candidates.append(str(win_default))
    home_default = Path.home() / ".local" / "bin" / "agy"
    if home_default.exists():
        candidates.append(str(home_default))

    for cand in candidates:
        if Path(cand).exists() or shutil.which(cand):
            return cand
    raise FileNotFoundError(
        "agy CLI 실행 파일을 찾지 못했습니다. --agy-bin 옵션이나 AGY_BIN 환경변수로 경로를 지정하세요."
    )


def run_agy_usage_json(agy_bin: str, timeout: int = 30) -> dict[str, Any]:
    """Execute `agy usage --json` cleanly without flashing a console window on Windows."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise fetch_limits.ApiError("network_error", "agy usage 실행 시간 초과(timeout)") from exc
    except OSError as exc:
        raise fetch_limits.ApiError("config_error", f"agy CLI 실행 실패 ({type(exc).__name__})") from exc

    if proc.returncode != 0:
        raise fetch_limits.ApiError("cli_error", f"agy usage 실행 실패 (exit={proc.returncode})")

    raw = (proc.stdout or "").strip()
    if not raw:
        raise fetch_limits.ApiError("parse_error", "agy usage --json 출력이 비어 있습니다.")

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise fetch_limits.ApiError("parse_error", "agy usage --json JSON 파싱 실패") from exc
    if not isinstance(payload, dict):
        raise fetch_limits.ApiError("parse_error", "agy usage --json 루트가 JSON 객체가 아닙니다.")
    if payload.get("status") not in (None, "SUCCESS"):
        raise fetch_limits.ApiError("cli_error", f"agy usage 상태 비정상 ({payload.get('status')})")
    return payload


def build_agy_document(payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Convert `agy usage --json` output into the standalone `agy.json` Gist document."""
    parsed = fetch_limits.parse_agy_quota_summary(payload, now)
    if not parsed:
        raise fetch_limits.ApiError("parse_error", "agy usage 응답에서 Gemini/Claude 한도 그룹을 찾지 못했습니다.")

    doc: dict[str, Any] = {
        "schema_version": fetch_limits.SCHEMA_VERSION,
        "updated_at": fetch_limits.to_iso_utc(now),
        "updated_kst": fetch_limits.format_kst_short(now),
        "source": "agy-cli",
    }
    for key in ("antigravity_gemini", "antigravity_claude"):
        if key in parsed:
            doc[key] = parsed[key]
        else:
            doc[key] = fetch_limits.make_unconfigured_item(key)
    return doc


def append_log(log_file: Path | None, message: str, now: datetime) -> None:
    if log_file is None:
        return
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        ts = now.astimezone(fetch_limits.KST).strftime("%Y-%m-%d %H:%M:%S KST")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {message}\n")
    except OSError:
        pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="공식 `agy usage --json`으로 Antigravity 한도를 읽어 Secret Gist의 agy.json만 갱신합니다."
    )
    parser.add_argument(
        "--gist",
        action="store_true",
        help="GIST_ID/GIST_TOKEN으로 Secret Gist의 agy.json만 PATCH합니다 (없으면 자동 생성).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="GIST_ID/GIST_TOKEN이 저장된 KEY=VALUE 설정 파일 경로 (환경변수가 우선).",
    )
    parser.add_argument(
        "--agy-bin",
        type=str,
        default=None,
        help="agy 실행 파일 경로 (생략 시 PATH 및 Windows 기본 설치 경로 자동 탐색).",
    )
    parser.add_argument(
        "--input-json",
        type=Path,
        default=None,
        help="agy 실행 대신 로컬 JSON 파일에서 입력 읽기 (테스트/디버깅용).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("agy.json"),
        help="로컬 모드 출력 파일 경로 (기본값: agy.json).",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="백그라운드 실행(pythonw/작업 스케줄러) 시 요약 로그를 남길 파일 경로 (토큰 미기록).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="파일/Gist에 쓰지 않고 생성될 agy.json만 stdout으로 출력합니다.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now = fetch_limits.utc_now()
    env = dict(os.environ)

    if args.env_file is not None:
        try:
            file_env = load_env_file(args.env_file)
        except OSError as exc:
            msg = f"[update_agy] 오류: 설정 파일 읽기 실패 ({type(exc).__name__})"
            print(msg, file=sys.stderr)
            append_log(args.log_file, msg, now)
            return 2
        for k, v in file_env.items():
            env.setdefault(k, v)

    try:
        if args.input_json is not None:
            payload = fetch_limits.parse_json_object(args.input_json.read_text(encoding="utf-8"))
        else:
            agy_bin = resolve_agy_bin(args.agy_bin, env)
            payload = run_agy_usage_json(agy_bin)
        agy_doc = build_agy_document(payload, now)
    except (FileNotFoundError, OSError) as exc:
        msg = f"[update_agy] 오류: {exc}"
        print(msg, file=sys.stderr)
        append_log(args.log_file, msg, now)
        return 2
    except fetch_limits.ApiError as exc:
        msg = f"[update_agy] 조회 실패 ({exc.code}): {exc.message}"
        print(msg, file=sys.stderr)
        append_log(args.log_file, msg, now)
        return 1

    gem = agy_doc["antigravity_gemini"]
    cld = agy_doc["antigravity_claude"]
    summary = (
        f"[update_agy] OK: GEM={gem['display_pct']}({gem['reset_kst']}) "
        f"AGC={cld['display_pct']}({cld['reset_kst']})"
    )

    if args.dry_run:
        sys.stdout.write(fetch_limits.dump_json(agy_doc))
        return 0

    if args.gist:
        try:
            gist_cfg = fetch_limits.get_gist_config(env)
        except fetch_limits.ApiError as exc:
            msg = f"[update_agy] 오류: {exc.message}"
            print(msg, file=sys.stderr)
            append_log(args.log_file, msg, now)
            return 2
        if gist_cfg is None:
            msg = "[update_agy] 오류: --gist 모드에는 GIST_ID와 GIST_TOKEN이 필요합니다."
            print(msg, file=sys.stderr)
            append_log(args.log_file, msg, now)
            return 2
        gist_id, gist_token = gist_cfg
        try:
            fetch_limits.gist_patch_file(
                gist_id,
                gist_token,
                fetch_limits.GIST_AGY_FILENAME,
                fetch_limits.dump_json(agy_doc),
            )
        except fetch_limits.ApiError as exc:
            msg = f"[update_agy] Gist 쓰기 실패 ({exc.code})"
            print(msg, file=sys.stderr)
            append_log(args.log_file, msg, now)
            return 1
        print(summary)
        append_log(args.log_file, summary, now)
        return 0

    fetch_limits.write_json_atomic(args.output, agy_doc)
    print(summary)
    append_log(args.log_file, summary, now)
    return 0


if __name__ == "__main__":
    sys.exit(main())
