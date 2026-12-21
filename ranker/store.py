"""Matchup storage: one SQLite row per decision, timestamped in UTC.

Kept in its own file (data/matchups.db by default) so re-running the exporter
can never touch your decisions.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS matchups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    decided_at  TEXT    NOT NULL,          -- UTC, ISO 8601
    album_a     TEXT    NOT NULL,          -- album key (artist + album, case-folded)
    album_b     TEXT    NOT NULL,
    winner      TEXT    NOT NULL,          -- equals album_a or album_b
    quartile    INTEGER,                   -- legacy: shared quartile (early picks only)
    a_artist    TEXT, a_album TEXT,        -- display names, for readability
    b_artist    TEXT, b_album TEXT,
    CHECK (winner IN (album_a, album_b)),
    CHECK (album_a <> album_b)
);
-- (decile column is added by MatchupStore for databases made before it existed)
CREATE INDEX IF NOT EXISTS idx_matchups_time ON matchups (decided_at);

-- Albums taken out of the pool (deluxe editions, singles...). Their matchups
-- stay in the table but are ignored, so restoring an album brings them back.
CREATE TABLE IF NOT EXISTS removed_albums (
    album_key   TEXT PRIMARY KEY,
    artist      TEXT,
    album       TEXT,
    removed_at  TEXT NOT NULL          -- UTC, ISO 8601
);
"""

COLUMNS = ["id", "decided_at", "album_a", "album_b", "winner", "quartile",
           "a_artist", "a_album", "b_artist", "b_album", "decile"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class MatchupStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(matchups)")}
        if "decile" not in cols:  # shared rating decile when the pair was drawn
            with self.conn:
                self.conn.execute("ALTER TABLE matchups ADD COLUMN decile INTEGER")

    def record(self, a: dict, b: dict, winner_key: str, decile: int | None,
               when: datetime | None = None) -> dict:
        when = when or datetime.now(timezone.utc)
        stamp = when.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO matchups (decided_at, album_a, album_b, winner, decile, "
                "a_artist, a_album, b_artist, b_album) VALUES (?,?,?,?,?,?,?,?,?)",
                (stamp, a["key"], b["key"], winner_key, decile,
                 a["artist"], a["album"], b["artist"], b["album"]))
        return self.get(cur.lastrowid)

    def get(self, matchup_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM matchups WHERE id = ?", (matchup_id,)).fetchone()
        return dict(row) if row else None

    def undo_last(self) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM matchups WHERE album_a NOT IN (SELECT album_key FROM removed_albums) "
            "AND album_b NOT IN (SELECT album_key FROM removed_albums) "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        with self.conn:
            self.conn.execute("DELETE FROM matchups WHERE id = ?", (row["id"],))
        return dict(row)

    def all(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM matchups ORDER BY id")]

    def active(self) -> list[dict]:
        """Matchups that involve no removed album, oldest first."""
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM matchups WHERE album_a NOT IN (SELECT album_key FROM removed_albums) "
            "AND album_b NOT IN (SELECT album_key FROM removed_albums) ORDER BY id")]

    # -- removed albums --------------------------------------------------------
    def remove_album(self, key: str, artist: str, album: str) -> dict:
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO removed_albums VALUES (?,?,?,?)",
                (key, artist, album, _now()))
        n = self.conn.execute("SELECT COUNT(*) FROM matchups WHERE album_a = ? OR album_b = ?",
                              (key, key)).fetchone()[0]
        return {"key": key, "artist": artist, "album": album, "matchups_dropped": n}

    def restore_album(self, key: str) -> bool:
        with self.conn:
            cur = self.conn.execute("DELETE FROM removed_albums WHERE album_key = ?", (key,))
        return cur.rowcount > 0

    def removed(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT album_key AS key, artist, album, removed_at FROM removed_albums "
            "ORDER BY removed_at DESC")]

    def removed_keys(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT album_key FROM removed_albums")}
