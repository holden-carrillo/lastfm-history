#!/usr/bin/env python3
"""Export your full Last.fm scrobble history to SQLite and CSV.

Usage:
    python lastfm_export.py              # sync everything, then write the CSV
    python lastfm_export.py --no-csv     # only update the SQLite database
    python lastfm_export.py --user NAME  # override LASTFM_USERNAME

The first run walks backwards through your whole history (200 scrobbles per
request). If it is interrupted, just run it again: it resumes from the oldest
scrobble already saved. Later runs only fetch scrobbles newer than the newest
one in the database.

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

API_URL = "https://ws.audioscrobbler.com/2.0/"
PAGE_SIZE = 200  # the API maximum for user.getRecentTracks
MIN_REQUEST_INTERVAL = 0.25  # seconds; stays well under Last.fm's rate limit
MAX_RETRIES = 6
RETRYABLE_API_ERRORS = {8, 11, 16, 29}  # operation failed, offline, temporary, rate limit
USER_AGENT = "lastfm-history-exporter/1.0"

SCHEMA = """
CREATE TABLE IF NOT EXISTS scrobbles (
    uts          INTEGER NOT NULL,
    played_at    TEXT    NOT NULL,
    artist       TEXT    NOT NULL,
    artist_mbid  TEXT,
    album        TEXT,
    album_mbid   TEXT,
    track        TEXT    NOT NULL,
    track_mbid   TEXT,
    url          TEXT,
    UNIQUE (uts, artist, album, track)
);
CREATE INDEX IF NOT EXISTS idx_scrobbles_uts ON scrobbles (uts);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

CSV_COLUMNS = [
    "uts", "played_at", "artist", "album", "track",
    "artist_mbid", "album_mbid", "track_mbid", "url",
]


class LastfmError(RuntimeError):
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

class LastfmClient:
    def __init__(self, api_key: str, user: str):
        self.api_key = api_key
        self.user = user
        self._last_request = 0.0

    def _get(self, params: dict) -> dict:
        query = {
            **params,
            "api_key": self.api_key,
            "format": "json",
        }
        url = API_URL + "?" + urllib.parse.urlencode(query)
        delay = 2.0
        for attempt in range(1, MAX_RETRIES + 1):
            wait = MIN_REQUEST_INTERVAL - (time.monotonic() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                # Last.fm returns API errors with 4xx codes and a JSON body.
                try:
                    data = json.loads(exc.read().decode("utf-8"))
                except Exception:
                    data = None
                if data is None or "error" not in data:
                    if exc.code >= 500 or exc.code == 429:
                        self._backoff(attempt, delay, f"HTTP {exc.code}")
                        delay *= 2
                        continue
                    raise LastfmError(f"HTTP {exc.code}: {exc.reason}") from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                self._backoff(attempt, delay, str(exc))
                delay *= 2
                continue

            if "error" in data:
                code, message = data.get("error"), data.get("message", "")
                if code in RETRYABLE_API_ERRORS:
                    self._backoff(attempt, delay, f"API error {code}: {message}")
                    delay *= 2
                    continue
                if code == 17:
                    message += (" (your listening history may be private: turn off"
                                " 'Hide recent listening' in Last.fm privacy settings)")
                raise LastfmError(f"Last.fm API error {code}: {message}")
            return data
        raise LastfmError(f"Giving up after {MAX_RETRIES} attempts")

    @staticmethod
    def _backoff(attempt: int, delay: float, reason: str) -> None:
        if attempt >= MAX_RETRIES:
            return
        print(f"  ! {reason}; retrying in {delay:.0f}s", file=sys.stderr)
        time.sleep(delay)

    def recent_tracks(self, from_uts: int | None = None, to_uts: int | None = None,
                      page: int = 1) -> tuple[list[dict], int]:
        """Return (scrobbles, total) for one page, newest first. Skips now-playing."""
        params = {
            "method": "user.getrecenttracks",
            "user": self.user,
            "limit": PAGE_SIZE,
            "page": page,
        }
        if from_uts is not None:
            params["from"] = from_uts
        if to_uts is not None:
            params["to"] = to_uts
        data = self._get(params)
        block = data.get("recenttracks", {})
        tracks = block.get("track", [])
        if isinstance(tracks, dict):  # a single result comes back as an object
            tracks = [tracks]
        total = int(block.get("@attr", {}).get("total", 0))
        rows = [parse_track(t) for t in tracks if "date" in t]
        return rows, total


def parse_track(t: dict) -> dict:
    uts = int(t["date"]["uts"])
    artist = t.get("artist") or {}
    album = t.get("album") or {}
    return {
        "uts": uts,
        "played_at": datetime.fromtimestamp(uts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "artist": artist.get("#text") or artist.get("name") or "",
        "artist_mbid": artist.get("mbid") or None,
        "album": album.get("#text") or "",
        "album_mbid": album.get("mbid") or None,
        "track": t.get("name") or "",
        "track_mbid": t.get("mbid") or None,
        "url": t.get("url") or None,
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
    conn.executemany(
        """INSERT OR IGNORE INTO scrobbles
           (uts, played_at, artist, artist_mbid, album, album_mbid, track, track_mbid, url)
           VALUES (:uts, :played_at, :artist, :artist_mbid, :album, :album_mbid,
                   :track, :track_mbid, :url)""",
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
    return conn.execute("SELECT MIN(uts), MAX(uts) FROM scrobbles").fetchone()


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #

def walk_backwards(client: LastfmClient, conn: sqlite3.Connection,
                   from_uts: int | None, to_uts: int | None, label: str) -> int:
    """Fetch every scrobble in [from_uts, to_uts], newest first, using the
    oldest timestamp seen as a moving cursor. Resumable because progress is
    simply what is already in the database."""
    added = 0
    total_reported = None
    cursor = to_uts
    page = 1
    while True:
        rows, total = client.recent_tracks(from_uts=from_uts, to_uts=cursor, page=page)
        if total_reported is None:
            total_reported = total
            print(f"{label}: about {total:,} scrobbles to check")
        if not rows:
            break
        added += insert_rows(conn, rows)
        oldest = min(r["uts"] for r in rows)
        stamp = datetime.fromtimestamp(oldest, tz=timezone.utc).strftime("%Y-%m-%d")
        print(f"  reached {stamp}  (+{added:,} new)", end="\r", flush=True)
        if len(rows) < PAGE_SIZE:
            break  # a short page means nothing older is left in the range
        if oldest == cursor:
            # A whole page shared one timestamp (bulk imports do this): page
            # through that second instead of moving the cursor.
            page += 1
        else:
            # Re-request the oldest second so scrobbles sharing a timestamp
            # across a page boundary are not lost (duplicates are ignored).
            cursor, page = oldest, 1
    print()
    return added


def sync(client: LastfmClient, conn: sqlite3.Connection) -> int:
    added = 0
    oldest, newest = uts_bounds(conn)

    if get_meta(conn, "backfill_complete") != "1":
        if oldest is None:
            print("Starting full history download.")
        else:
            print("Resuming full history download from the oldest saved scrobble.")
        added += walk_backwards(client, conn, None, oldest, "History")
        set_meta(conn, "backfill_complete", "1")

    if newest is not None:
        added += walk_backwards(client, conn, newest + 1, None, "New scrobbles")

    set_meta(conn, "last_sync", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return added


def export_csv(conn: sqlite3.Connection, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    cur = conn.execute(f"SELECT {', '.join(CSV_COLUMNS)} FROM scrobbles ORDER BY uts")
    count = 0
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_COLUMNS)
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
    p.add_argument("--user", default=os.environ.get("LASTFM_USERNAME"),
                   help="Last.fm username (default: LASTFM_USERNAME)")
    p.add_argument("--db", type=Path, default=here / "data" / "scrobbles.db",
                   help="SQLite database path (default: data/scrobbles.db)")
    p.add_argument("--csv", type=Path, default=here / "data" / "scrobbles.csv",
                   help="CSV output path (default: data/scrobbles.csv)")
    p.add_argument("--no-csv", action="store_true", help="skip writing the CSV")
    p.add_argument("--csv-only", action="store_true",
                   help="write the CSV from the database without calling the API")
    args = p.parse_args(argv)

    conn = open_db(args.db)

    if not args.csv_only:
        api_key = os.environ.get("LASTFM_API_KEY")
        if not api_key:
            p.error("LASTFM_API_KEY is not set. Copy .env.example to .env and fill it in.")
        if not args.user:
            p.error("No username. Set LASTFM_USERNAME in .env or pass --user.")
        client = LastfmClient(api_key, args.user)
        try:
            added = sync(client, conn)
        except KeyboardInterrupt:
            print("\nInterrupted. Progress is saved; run again to resume.")
            return 130
        except LastfmError as exc:
            print(f"\nError: {exc}", file=sys.stderr)
            print("Progress so far is saved; run again to resume.", file=sys.stderr)
            return 1
        total = conn.execute("SELECT COUNT(*) FROM scrobbles").fetchone()[0]
        print(f"Added {added:,} scrobbles. Database now holds {total:,}: {args.db}")

    if not args.no_csv:
        n = export_csv(conn, args.csv)
        print(f"Wrote {n:,} rows to {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
