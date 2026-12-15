#!/usr/bin/env python3
"""Sync Liftosaur workout history from its API into the training store.

Read-only against Liftosaur (GET only). Needs a Liftosaur Premium API key.
Run it from cron or a systemd timer; it does one sync and exits. Example cron
line (every 30 minutes, 14-day window):

    */30 * * * * COACH_DATA_DIR=/path/to/data /path/to/repo/scripts/sync_liftosaur.py

Usage:
    python scripts/sync_liftosaur.py [--dry-run] [--since YYYY-MM-DD]
                                     [--until YYYY-MM-DD] [--all]

--dry-run   fetch and parse, print counts by date, write nothing (the store is
            never opened, no log line).
--since     window start (default: 14 days ago). Use it to backfill in slices.
--all       full history, no startDate. Exclusive with --since.

Env:
    COACH_DATA_DIR (required)  data directory (store, log, aliases.yaml, key file)
    DB_PATH            default "$COACH_DATA_DIR/training.db"
    LIFTOSAUR_ENV_PATH default "$COACH_DATA_DIR/liftosaur.env"; the API key is
                       read BY PATH from the line LIFTOSAUR_API_KEY=... and is
                       never taken from the environment or logged
    LIFTOSAUR_LOG_PATH default "$COACH_DATA_DIR/liftosaur-log.jsonl"; one JSONL
                       line per real run: ts, status, counts, first bad record
    LIFTOSAUR_API_BASE default "https://www.liftosaur.com/api/v1"
    COACH_TZ           IANA zone used for session dates (default UTC)

A real run fetches and parses everything before opening the store. If the API
fails (auth, budget, HTTP), nothing is written. If only some records are
unparseable, the good ones are ingested, the bad ones are logged with id and
error, status is "failed" and the exit code is 1. Exit 2 is a config error.
No model is involved anywhere in this path.
"""

import argparse
import json
import os
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from strength_coach import aliases, db  # noqa: E402
from strength_coach import config as scconfig  # noqa: E402
from strength_coach.adapters import liftosaur_api  # noqa: E402
from strength_coach.canonical import Canonicalizer, seed_aliases  # noqa: E402

LOOKBACK_DAYS = 14


def _day(s: str) -> str:
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {s!r}") from None


def _append_log(path: str, entry: dict) -> None:
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        print(f"warning: could not append to {path}: {e}", file=sys.stderr)


def reconcile(conn, sessions: list) -> None:
    """db.ingest matches on (source, date, workout, key). Sessions imported
    from the JSON export used the UTC date and another workout label, so adopt
    the stored row's date/workout when the record id is already there;
    otherwise a backfill would duplicate them."""
    for s in sessions:
        row = conn.execute(
            "SELECT date, workout FROM sessions WHERE source=? AND source_session_key=?",
            (s.source, s.source_session_key)).fetchone()
        if row:
            s.date, s.workout = row[0], row[1]


def main(argv=None, client=None) -> int:
    ap = argparse.ArgumentParser(description="Sync Liftosaur history from its API.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--since", type=_day)
    ap.add_argument("--until", type=_day)
    ap.add_argument("--all", action="store_true", help="full backfill, no startDate")
    args = ap.parse_args(argv)
    if args.all and args.since:
        ap.error("--all and --since are exclusive")

    try:
        data_dir = scconfig.require(os.environ.get("COACH_DATA_DIR", ""), need_db=False)
    except scconfig.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    db_path = os.environ.get("DB_PATH", os.path.join(data_dir, "training.db"))
    env_path = os.environ.get(
        "LIFTOSAUR_ENV_PATH", os.path.join(data_dir, "liftosaur.env"))
    log_path = os.environ.get(
        "LIFTOSAUR_LOG_PATH", os.path.join(data_dir, "liftosaur-log.jsonl"))

    since = None if args.all else args.since or (
        datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    entry = {"ts": datetime.now(timezone.utc).isoformat(), "since": since,
             "until": args.until}
    try:
        if client is None:
            client = liftosaur_api.make_client(liftosaur_api.read_api_key(env_path))
        res = liftosaur_api.fetch_all(since, args.until, client)
        sessions = res.parsed.sessions
        entry.update(seen=res.seen, sessions=len(sessions), bad_records=len(res.bad))
        if res.bad:
            entry["first_bad"] = res.bad[0]

        if args.dry_run:
            print(f"dry run: {res.seen} record(s), {len(sessions)} session(s), "
                  f"{len(res.bad)} unparseable")
            for d, n in sorted(Counter(s.date for s in sessions).items()):
                print(f"  {d}  {n} session(s)")
            for b in res.bad:
                print(f"  bad record {b['id']}: {b['error']}", file=sys.stderr)
            return 1 if res.bad else 0

        new = upd = 0
        conn = db.connect(db_path)
        try:
            db.init_schema(conn)
            seed_aliases(conn, aliases.load(data_dir))
            if sessions:
                reconcile(conn, sessions)
                summary = db.ingest(conn, res.parsed, Canonicalizer(conn).resolve)
                new, upd = summary["new_count"], summary["updated_count"]
        finally:
            conn.close()
        entry.update(new_count=new, updated_count=upd,
                     status="failed" if res.bad else "ok")
        if res.bad:
            entry["error"] = (f"{len(res.bad)} unparseable record(s): "
                              f"{res.bad[0]['id']}: {res.bad[0]['error']}")
        print(f"synced: {res.seen} seen, {new} new, {upd} already logged, "
              f"{len(res.bad)} unparseable")
    except Exception as e:  # noqa: BLE001 - log every failure, exit non-zero
        entry.update(status="failed", error=str(e))
        print(f"error: {e}", file=sys.stderr)
        if not args.dry_run:
            _append_log(log_path, entry)
        return 1
    _append_log(log_path, entry)
    return 0 if entry["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
