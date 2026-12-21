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
    quartile    INTEGER,                   -- shared quartile when it was shown
    a_artist    TEXT, a_album TEXT,        -- display names, for readability
    b_artist    TEXT, b_album TEXT,
    CHECK (winner IN (album_a, album_b)),
    CHECK (album_a <> album_b)
);
CREATE INDEX IF NOT EXISTS idx_matchups_time ON matchups (decided_at);
"""

COLUMNS = ["id", "decided_at", "album_a", "album_b", "winner", "quartile",
           "a_artist", "a_album", "b_artist", "b_album"]


class MatchupStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def record(self, a: dict, b: dict, winner_key: str, quartile: int | None,
               when: datetime | None = None) -> dict:
        when = when or datetime.now(timezone.utc)
        stamp = when.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO matchups (decided_at, album_a, album_b, winner, quartile, "
                "a_artist, a_album, b_artist, b_album) VALUES (?,?,?,?,?,?,?,?,?)",
                (stamp, a["key"], b["key"], winner_key, quartile,
                 a["artist"], a["album"], b["artist"], b["album"]))
        return self.get(cur.lastrowid)

    def get(self, matchup_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM matchups WHERE id = ?", (matchup_id,)).fetchone()
        return dict(row) if row else None

    def undo_last(self) -> dict | None:
        row = self.conn.execute("SELECT * FROM matchups ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        with self.conn:
            self.conn.execute("DELETE FROM matchups WHERE id = ?", (row["id"],))
        return dict(row)

    def all(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM matchups ORDER BY id")]

    def recent(self, limit: int = 15) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM matchups ORDER BY id DESC LIMIT ?", (limit,))]
