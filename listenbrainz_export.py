#!/usr/bin/env python3
"""Export your full ListenBrainz listening history to SQLite and CSV.

Usage:
    python listenbrainz_export.py              # sync everything, then write the CSV
    python listenbrainz_export.py --no-csv     # only update the SQLite database
    python listenbrainz_export.py --user NAME  # override LISTENBRAINZ_USERNAME

The first run walks backwards through your whole history (1,000 listens per
request). If it is interrupted, just run it again: it resumes from the oldest
listen already saved. Later runs only fetch listens newer than the newest one
in the database.

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_ROOT = "https://api.listenbrainz.org/1"
PAGE_SIZE = 1000  # the API maximum for /user/<name>/listens
MAX_RETRIES = 6
USER_AGENT = "listenbrainz-history-exporter/1.0"

SCHEMA = """
CREATE TABLE IF NOT EXISTS listens (
    uts             INTEGER NOT NULL,
    played_at       TEXT    NOT NULL,
    artist          TEXT    NOT NULL,
    album           TEXT,
    track           TEXT    NOT NULL,
    duration_ms     INTEGER,
    recording_mbid  TEXT,
    release_mbid    TEXT,
    artist_mbids    TEXT,
    recording_msid  TEXT,
    source          TEXT,
    UNIQUE (uts, artist, album, track)
);
CREATE INDEX IF NOT EXISTS idx_listens_uts ON listens (uts);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

COLUMNS = [
    "uts", "played_at", "artist", "album", "track", "duration_ms",
    "recording_mbid", "release_mbid", "artist_mbids", "recording_msid", "source",
]


class ListenBrainzError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=value lines, # comments, optional quotes."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #

class ListenBrainzClient:
    def __init__(self, user: str, token: str | None = None):
        self.user = user
        self.token = token or None

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = f"{API_ROOT}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"User-Agent": USER_AGENT}
        if self.token:
            headers["Authorization"] = f"Token {self.token}"
        delay = 2.0
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=60) as resp:
                    self._respect_rate_limit(resp.headers)
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise ListenBrainzError(
                        f"User '{self.user}' not found on ListenBrainz") from exc
                if exc.code == 401:
                    raise ListenBrainzError(
                        "ListenBrainz rejected the token. Check LISTENBRAINZ_TOKEN "
                        "(or leave it blank; it is optional for reading).") from exc
                if exc.code == 429:
                    wait = _float(exc.headers.get("X-RateLimit-Reset-In"), delay)
                    self._retry(attempt, wait + 1, "rate limited")
                    continue
                if exc.code >= 500:
                    self._retry(attempt, delay, f"HTTP {exc.code}")
                    delay *= 2
                    continue
                raise ListenBrainzError(f"HTTP {exc.code}: {exc.reason}") from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                self._retry(attempt, delay, str(exc))
                delay *= 2
                continue
        raise ListenBrainzError(f"Giving up after {MAX_RETRIES} attempts")

    @staticmethod
    def _respect_rate_limit(headers) -> None:
        remaining = headers.get("X-RateLimit-Remaining")
        if remaining is not None and _float(remaining, 1) <= 1:
            time.sleep(_float(headers.get("X-RateLimit-Reset-In"), 1) + 0.5)

    @staticmethod
    def _retry(attempt: int, wait: float, reason: str) -> None:
        if attempt >= MAX_RETRIES:
            return
        print(f"  ! {reason}; retrying in {wait:.0f}s", file=sys.stderr)
        time.sleep(wait)

    def listen_count(self) -> int | None:
        try:
            data = self._get(f"/user/{urllib.parse.quote(self.user)}/listen-count")
            return int(data.get("payload", {}).get("count"))
        except (ListenBrainzError, TypeError, ValueError):
            return None

    def listens(self, max_ts: int | None = None) -> list[dict]:
        """One page of listens older than max_ts (exclusive), newest first."""
        params = {"count": PAGE_SIZE}
        if max_ts is not None:
            params["max_ts"] = max_ts
        data = self._get(f"/user/{urllib.parse.quote(self.user)}/listens", params)
        items = data.get("payload", {}).get("listens", [])
        return [parse_listen(x) for x in items if x.get("listened_at")]


def _float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_listen(x: dict) -> dict:
    uts = int(x["listened_at"])
    meta = x.get("track_metadata") or {}
    info = meta.get("additional_info") or {}
    mapping = meta.get("mbid_mapping") or {}
    artist_mbids = mapping.get("artist_mbids") or info.get("artist_mbids") or []
    duration = info.get("duration_ms")
    if duration is None and info.get("duration") is not None:
        duration = int(float(info["duration"]) * 1000)
    return {
        "uts": uts,
        "played_at": datetime.fromtimestamp(uts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "artist": meta.get("artist_name") or "",
        "album": meta.get("release_name") or "",
        "track": meta.get("track_name") or "",
        "duration_ms": int(duration) if duration is not None else None,
        "recording_mbid": mapping.get("recording_mbid") or info.get("recording_mbid"),
        "release_mbid": mapping.get("release_mbid") or info.get("release_mbid"),
        "artist_mbids": ";".join(artist_mbids) or None,
        "recording_msid": x.get("recording_msid") or info.get("recording_msid"),
        "source": info.get("music_service_name") or info.get("music_service")
                  or info.get("submission_client"),
    }


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #

def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def insert_rows(conn: sqlite3.Connection, rows: list[dict]) -> int:
    before = conn.total_changes
    placeholders = ", ".join(f":{c}" for c in COLUMNS)
    conn.executemany(
        f"INSERT OR IGNORE INTO listens ({', '.join(COLUMNS)}) VALUES ({placeholders})",
        rows,
    )
    conn.commit()
    return conn.total_changes - before


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
    conn.commit()


def uts_bounds(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
    return conn.execute("SELECT MIN(uts), MAX(uts) FROM listens").fetchone()


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #

def walk_backwards(client: ListenBrainzClient, conn: sqlite3.Connection,
                   start_before: int | None, stop_at: int | None) -> int:
    """Fetch listens newest-first, starting just before `start_before` (or now)
    and stopping once we reach `stop_at` (or the beginning of the history).
    Progress lives in the database, so an interrupted walk can be resumed."""
    added = 0
    cursor = start_before
    while True:
        rows = client.listens(max_ts=cursor)
        if not rows:
            break
        added += insert_rows(conn, rows)
        oldest = min(r["uts"] for r in rows)
        stamp = datetime.fromtimestamp(oldest, tz=timezone.utc).strftime("%Y-%m-%d")
        print(f"  reached {stamp}  (+{added:,} new)", end="\r", flush=True)
        if stop_at is not None and oldest <= stop_at:
            break
        if len(rows) < PAGE_SIZE:
            break  # a short page means nothing older is left
        # max_ts is exclusive. Asking for "< oldest + 1" re-reads the oldest
        # second so listens sharing a timestamp across a page boundary are not
        # lost (duplicates are ignored). If an entire page shares one second,
        # step past it to avoid looping forever.
        next_cursor = oldest + 1
        cursor = next_cursor if next_cursor != cursor else oldest
    print()
    return added


def sync(client: ListenBrainzClient, conn: sqlite3.Connection) -> int:
    total = client.listen_count()
    if total is not None:
        print(f"ListenBrainz reports {total:,} listens for {client.user}.")

    added = 0
    oldest, newest = uts_bounds(conn)

    if get_meta(conn, "backfill_complete") != "1":
        if oldest is None:
            print("Starting full history download.")
        else:
            print("Resuming full history download from the oldest saved listen.")
        # Resume at the oldest saved second (+1 so same-second listens are re-read).
        added += walk_backwards(client, conn, None if oldest is None else oldest + 1, None)
        set_meta(conn, "backfill_complete", "1")

    if newest is not None:
        print("Fetching new listens.")
        added += walk_backwards(client, conn, None, newest)

    set_meta(conn, "last_sync", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return added


def export_csv(conn: sqlite3.Connection, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    cur = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM listens ORDER BY uts")
    count = 0
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(COLUMNS)
        for row in cur:
            writer.writerow(row)
            count += 1
    return count


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    load_dotenv(here / ".env")

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--user", default=os.environ.get("LISTENBRAINZ_USERNAME"),
                   help="ListenBrainz username (default: LISTENBRAINZ_USERNAME)")
    p.add_argument("--db", type=Path, default=here / "data" / "listens.db",
                   help="SQLite database path (default: data/listens.db)")
    p.add_argument("--csv", type=Path, default=here / "data" / "listens.csv",
                   help="CSV output path (default: data/listens.csv)")
    p.add_argument("--no-csv", action="store_true", help="skip writing the CSV")
    p.add_argument("--csv-only", action="store_true",
                   help="write the CSV from the database without calling the API")
    args = p.parse_args(argv)

    conn = open_db(args.db)

    if not args.csv_only:
        if not args.user:
            p.error("No username. Set LISTENBRAINZ_USERNAME in .env or pass --user.")
        client = ListenBrainzClient(args.user, os.environ.get("LISTENBRAINZ_TOKEN"))
        try:
            added = sync(client, conn)
        except KeyboardInterrupt:
            print("\nInterrupted. Progress is saved; run again to resume.")
            return 130
        except ListenBrainzError as exc:
            print(f"\nError: {exc}", file=sys.stderr)
            print("Progress so far is saved; run again to resume.", file=sys.stderr)
            return 1
        total = conn.execute("SELECT COUNT(*) FROM listens").fetchone()[0]
        print(f"Added {added:,} listens. Database now holds {total:,}: {args.db}")

    if not args.no_csv:
        n = export_csv(conn, args.csv)
        print(f"Wrote {n:,} rows to {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
