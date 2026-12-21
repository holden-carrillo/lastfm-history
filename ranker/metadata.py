"""Release years from MusicBrainz, cached in data/album_meta.db.

ListenBrainz gives most listens a MusicBrainz release ID. For each album in
the pool we look up that release's *release group* and keep its first release
date, so a 2016 remaster of a 1977 album still counts as 1977.

MusicBrainz allows about one request per second without an account, so the
first run over a few hundred albums takes several minutes. Results are cached;
later runs only look up albums that are new to the pool.

    python3 -m ranker.metadata          # fill in missing years, then exit
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

MB_ROOT = "https://musicbrainz.org/ws/2"
USER_AGENT = "lastfm-history-album-ranker/1.0 (personal listening-history tool)"
MIN_INTERVAL = 1.1  # seconds between requests, per MusicBrainz rate limit

SCHEMA = """
CREATE TABLE IF NOT EXISTS release_meta (
    release_mbid        TEXT PRIMARY KEY,
    year                INTEGER,      -- NULL when MusicBrainz has no date
    first_release_date  TEXT,
    status              TEXT NOT NULL, -- ok | notfound
    fetched_at          TEXT NOT NULL
);
"""


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_release_date(mbid: str, get_json: Callable[[str], dict] = _get_json) -> str | None:
    """First release date of the release's release group ('YYYY', 'YYYY-MM' or
    'YYYY-MM-DD'), falling back to the release's own date. None if unknown."""
    data = get_json(f"{MB_ROOT}/release/{mbid}?inc=release-groups&fmt=json")
    rg = data.get("release-group") or {}
    return rg.get("first-release-date") or data.get("date") or None


def year_of(date: str | None) -> int | None:
    if date and len(date) >= 4 and date[:4].isdigit():
        return int(date[:4])
    return None


class YearCache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()
        self.years: dict[str, int | None] = dict(
            self.conn.execute("SELECT release_mbid, year FROM release_meta"))

    def known(self, mbid: str) -> bool:
        return mbid in self.years

    def put(self, mbid: str, date: str | None, status: str) -> None:
        year = year_of(date)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO release_meta VALUES (?,?,?,?,?)",
                (mbid, year, date, status, stamp))
            self.years[mbid] = year


class YearFetcher:
    """Looks up missing years one request at a time; safe to run in a thread."""

    def __init__(self, cache: YearCache, get_json: Callable[[str], dict] = _get_json,
                 sleep: Callable[[float], None] = time.sleep):
        self.cache = cache
        self.get_json = get_json
        self.sleep = sleep
        self.pending = 0
        self.running = False
        self.last_error: str | None = None

    def run(self, mbids: Iterable[str], verbose: bool = False) -> int:
        todo = [m for m in dict.fromkeys(mbids) if m and not self.cache.known(m)]
        self.pending, self.running, done = len(todo), True, 0
        try:
            for i, mbid in enumerate(todo):
                if i:
                    self.sleep(MIN_INTERVAL)
                try:
                    self.cache.put(mbid, fetch_release_date(mbid, self.get_json), "ok")
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        self.cache.put(mbid, None, "notfound")
                    else:  # 503 = rate limited; leave uncached so a later run retries
                        self.last_error = f"HTTP {exc.code}"
                        self.sleep(5)
                except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                    self.last_error = str(exc)
                    self.sleep(5)
                self.pending -= 1
                done += 1
                if verbose:
                    print(f"  {done}/{len(todo)} release years looked up", end="\r", flush=True)
        finally:
            self.running = False
        if verbose and todo:
            print()
        return done

    def start(self, mbids: Iterable[str]) -> threading.Thread:
        mbids = list(mbids)
        self.pending = sum(1 for m in set(mbids) if m and not self.cache.known(m))
        t = threading.Thread(target=self.run, args=(mbids,), daemon=True)
        t.start()
        return t


def main() -> int:
    import argparse

    from .albums import load_albums

    root = Path(__file__).resolve().parent.parent
    p = argparse.ArgumentParser(description="Look up release years on MusicBrainz.")
    p.add_argument("--listens", type=Path, default=root / "data" / "listens.db")
    p.add_argument("--meta", type=Path, default=root / "data" / "album_meta.db")
    p.add_argument("--min-plays", type=int, default=50)
    args = p.parse_args()
    albums = load_albums(args.listens, args.min_plays)
    cache = YearCache(args.meta)
    n = YearFetcher(cache).run((a.release_mbid for a in albums if a.release_mbid), verbose=True)
    with_year = sum(1 for a in albums if a.release_mbid and cache.years.get(a.release_mbid))
    print(f"Looked up {n} releases. {with_year} of {len(albums)} albums have a year.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
