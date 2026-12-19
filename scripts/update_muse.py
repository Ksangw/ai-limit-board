#!/usr/bin/env python3
"""Update ONLY muse.json in a Secret Gist (or a local muse.json file).

Designed for a lightweight Linux cron job on the Muse VM so Muse AI tokens
are not spent on periodic status pushes.

Examples:
  GIST_ID=... GIST_TOKEN=... python3 scripts/update_muse.py --gist --remaining-pct 74 --reset-at "2026-12-27T00:00:00Z"
  GIST_ID=... GIST_TOKEN=... python3 scripts/update_muse.py --gist --used-pct 26 --reset-at "2026-12-27T00:00:00Z"
  python3 scripts/update_muse.py --remaining-pct 74 --reset-at "2026-12-27T00:00:00Z" --dry-run

Standard library only (Python 3.10+). Tokens are read from environment variables only.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

# Allow running directly as `python3 scripts/update_muse.py`
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_limits  # noqa: E402


def build_muse_item(
    *,
    remaining_pct: float,
    reset_dt: datetime | None,
    status: str,
    note: str | None,
    now: datetime,
) -> dict[str, Any]:
    rem = fetch_limits.clamp_pct(remaining_pct)
    return {
        "label": "Muse",
        "short_label": "MUS",
        "status": status,
        "remaining_pct": rem,
        "ring_pct": fetch_limits.to_ring_pct(rem),
        "display_pct": fetch_limits.to_display_pct(rem),
        "reset_at": fetch_limits.to_iso_utc(reset_dt),
        "reset_kst": fetch_limits.format_kst_short(reset_dt),
        "updated_at": fetch_limits.to_iso_utc(now),
        "updated_kst": fetch_limits.format_kst_short(now),
        "windows": {
            "weekly": fetch_limits.build_window(remaining_pct=rem, reset_dt=reset_dt),
        },
        "note": note if note is not None else "Muse VM cron에서 자동 갱신됨",
        "error": None,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Secret Gist의 muse.json만 (또는 로컬 muse.json 파일만) 안전하게 갱신합니다."
    )
    pct_group = parser.add_mutually_exclusive_group(required=True)
    pct_group.add_argument(
        "--remaining-pct",
        type=float,
        help="Muse 주간 남은 한도 (%%) — 0~100 사이 숫자",
    )
    pct_group.add_argument(
        "--used-pct",
        type=float,
        help="Muse 주간 사용 한도 (%%) — 0~100 사이 숫자 (남은 %% = 100 - 사용 %%)",
    )
    parser.add_argument(
        "--reset-at",
        type=str,
        default=None,
        help="리셋 시각 (ISO-8601 UTC/KST 또는 Unix epoch)",
    )
    parser.add_argument(
        "--status",
        type=str,
        default="ok",
        choices=("ok", "stale", "error"),
        help="상태 값 (기본값: ok)",
    )
    parser.add_argument(
        "--note",
        type=str,
        default=None,
        help="선택 메모",
    )
    parser.add_argument(
        "--gist",
        action="store_true",
        help="GIST_ID/GIST_TOKEN 환경변수로 Secret Gist의 muse.json만 PATCH합니다.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("muse.json"),
        help="로컬 모드 출력 파일 경로 (기본값: muse.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="파일/Gist에 쓰지 않고 생성될 JSON만 stdout으로 출력합니다.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now = fetch_limits.utc_now()

    if args.remaining_pct is not None:
        rem = fetch_limits.clamp_pct(args.remaining_pct)
    else:
        rem = fetch_limits.clamp_pct(100.0 - float(args.used_pct))

    reset_dt = fetch_limits.parse_timestamp(args.reset_at, now=now) if args.reset_at else None
    if args.reset_at and reset_dt is None:
        print(
            f"[update_muse] 오류: reset_at 시각을 해석할 수 없습니다: {args.reset_at}",
            file=sys.stderr,
        )
        return 2

    muse_item = build_muse_item(
        remaining_pct=rem,
        reset_dt=reset_dt,
        status=args.status,
        note=args.note,
        now=now,
    )

    if args.dry_run:
        sys.stdout.write(fetch_limits.dump_json(muse_item))
        return 0

    if args.gist:
        try:
            gist_cfg = fetch_limits.get_gist_config(dict(os.environ))
        except fetch_limits.ApiError as exc:
            print(f"[update_muse] 오류: {exc.message}", file=sys.stderr)
            return 2
        if gist_cfg is None:
            print(
                "[update_muse] 오류: --gist 모드에는 GIST_ID와 GIST_TOKEN 환경변수가 필요합니다.",
                file=sys.stderr,
            )
            return 2
        gist_id, gist_token = gist_cfg
        try:
            fetch_limits.gist_patch_file(
                gist_id,
                gist_token,
                fetch_limits.GIST_MUSE_FILENAME,
                fetch_limits.dump_json(muse_item),
            )
        except fetch_limits.ApiError as exc:
            print(f"[update_muse] Gist 쓰기 실패 ({exc.code})", file=sys.stderr)
            return 1
        print(f"[update_muse] OK: rem={muse_item['display_pct']} reset_kst={muse_item['reset_kst']}")
        return 0

    fetch_limits.write_json_atomic(args.output, muse_item)
    print(f"[update_muse] OK: rem={muse_item['display_pct']} reset_kst={muse_item['reset_kst']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
