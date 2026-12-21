"""Build the album pool from the exporter's listens database.

An album is identified by (artist, album) compared case-insensitively, so
"Radiohead / OK Computer" and "radiohead / ok computer" are one album. Listens
with no album name are ignored.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SEP = "\u241f"  # visible "unit separator" symbol; never appears in real titles


def album_key(artist: str, album: str) -> str:
    return f"{' '.join(artist.split()).casefold()}{SEP}{' '.join(album.split()).casefold()}"


@dataclass
class Album:
    key: str
    artist: str
    album: str
    plays: int
    release_mbid: str | None
    first_uts: int
    last_uts: int

    def to_json(self) -> dict:
        return {
            "key": self.key, "artist": self.artist, "album": self.album,
            "plays": self.plays, "release_mbid": self.release_mbid,
            "first_uts": self.first_uts, "last_uts": self.last_uts,
        }


@dataclass
class _Acc:
    plays: int = 0
    first: int = 0
    last: int = 0
    names: Counter = field(default_factory=Counter)
    mbids: Counter = field(default_factory=Counter)


def load_albums(db_path: Path, min_plays: int = 50) -> list[Album]:
    """Albums with at least `min_plays` listens, most played first."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT artist, album, release_mbid, uts FROM listens "
            "WHERE album IS NOT NULL AND TRIM(album) <> ''")
        accs: dict[str, _Acc] = {}
        for artist, album, mbid, uts in rows:
            key = album_key(artist, album)
            acc = accs.get(key)
            if acc is None:
                acc = accs[key] = _Acc(first=uts, last=uts)
            acc.plays += 1
            acc.first = min(acc.first, uts)
            acc.last = max(acc.last, uts)
            acc.names[(artist.strip(), album.strip())] += 1
            if mbid and UUID_RE.match(mbid):
                acc.mbids[mbid] += 1
    finally:
        conn.close()

    albums = []
    for key, acc in accs.items():
        if acc.plays < min_plays:
            continue
        artist, album = acc.names.most_common(1)[0][0]  # most common spelling
        mbid = acc.mbids.most_common(1)[0][0] if acc.mbids else None
        albums.append(Album(key, artist, album, acc.plays, mbid, acc.first, acc.last))
    albums.sort(key=lambda a: (-a.plays, a.artist.casefold(), a.album.casefold()))
    return albums


def buckets(ordered: list, k: int = 10) -> list[int]:
    """Bucket (1..k) for each item of an already-sorted list, in k equal-sized
    groups by position, so ties at a boundary can't unbalance them. Small lists
    get fewer buckets so every bucket holds at least two items."""
    n = len(ordered)
    k = max(1, min(k, n // 2))
    return [1 + (i * k) // n for i in range(n)]
