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
    quartile: int = 0  # 1 = most played quarter, 4 = least played

    def to_json(self) -> dict:
        return {
            "key": self.key, "artist": self.artist, "album": self.album,
            "plays": self.plays, "release_mbid": self.release_mbid,
            "first_uts": self.first_uts, "last_uts": self.last_uts,
            "quartile": self.quartile,
        }


@dataclass
class _Acc:
    plays: int = 0
    first: int = 0
    last: int = 0
    names: Counter = field(default_factory=Counter)
    mbids: Counter = field(default_factory=Counter)


def load_albums(db_path: Path, min_plays: int = 50) -> list[Album]:
    """Albums with at least `min_plays` listens, most played first, with quartiles."""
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
    assign_quartiles(albums)
    return albums


def assign_quartiles(albums: list[Album]) -> None:
    """Sort by play count (desc) and cut into four equal-sized groups by rank.

    Ranking by position rather than by play-count thresholds keeps the groups
    the same size; albums tied on plays at a boundary are split by name.
    """
    albums.sort(key=lambda a: (-a.plays, a.artist.casefold(), a.album.casefold()))
    n = len(albums)
    for i, a in enumerate(albums):
        a.quartile = 1 + (i * 4) // n if n else 0
