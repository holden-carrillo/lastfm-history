"""Local web server for the album ranker.

    python3 -m ranker            # then open http://127.0.0.1:8765

Serves one HTML page and a small JSON API. Binds to 127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import random
import secrets
import threading
import webbrowser
from datetime import datetime, timezone
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .albums import Album, load_albums, quartiles
from .metadata import YearCache, YearFetcher
from .models import BASE, MODELS, RatingModel, get_model
from .store import COLUMNS, MatchupStore

STATIC = Path(__file__).resolve().parent / "static"
RECENT_PAIR_WINDOW = 30  # avoid re-showing a pair judged in the last N matchups
ISSUED_PAIRS_KEPT = 200  # drawn-but-unjudged pairs remembered for voting


def score(rating: float, average: float) -> float:
    """0-10 display score: 10 x the chance of beating an average album.

    For Bradley-Terry (and Elo) on the 400-point scale, P(win) against an
    opponent rated `average` is 1 / (1 + 10^((average - rating) / 400)).
    An album at the pool average scores 5.0.
    """
    return 10.0 / (1.0 + 10.0 ** ((average - rating) / 400.0))


class Ranker:
    """Album pool + matchup store + rating model. Thread-safe via one lock.

    Quartiles are by current rating (ties broken by listen count), computed
    within whatever year filter is active, so a matchup is always between
    albums you currently rate about the same.
    """

    def __init__(self, listens_db: Path, store: MatchupStore, model: RatingModel,
                 min_plays: int = 50, years: YearCache | None = None,
                 rng: random.Random | None = None):
        self.listens_db = listens_db
        self.store = store
        self.model = model
        self.min_plays = min_plays
        self.years = years
        self.fetcher: YearFetcher | None = None
        self.rng = rng or random.Random()
        self.lock = threading.Lock()
        self._albums: dict[str, Album] = {}
        self._mtime: float | None = None
        self._issued: OrderedDict[str, dict] = OrderedDict()
        self._avg_rating = BASE

    # -- album pool, reloaded when the exporter updates listens.db ----------
    def albums(self) -> dict[str, Album]:
        mtime = self.listens_db.stat().st_mtime
        if mtime != self._mtime:
            self._albums = {a.key: a for a in load_albums(self.listens_db, self.min_plays)}
            self._mtime = mtime
        return self._albums

    def year(self, a: Album) -> int | None:
        if self.years is None or not a.release_mbid:
            return None
        return self.years.years.get(a.release_mbid)

    # -- core computation ----------------------------------------------------
    def _snapshot(self, year_from: int | None, year_to: int | None):
        """Ratings for everything, and the filtered pool sorted by rating with
        its quartiles. Returns (history, ratings, records, pool, quartile_of)."""
        removed = self.store.removed_keys()
        albums = {k: a for k, a in self.albums().items() if k not in removed}
        # Matchups with a removed album are left out entirely. Matchups whose
        # albums merely fell below --min-plays still count; the model simply
        # rates the absent albums too.
        history = self.store.active()
        matches = [(m["album_a"], m["album_b"], m["winner"]) for m in history]
        ratings = self.model.rate(albums.keys(), matches)
        # The "average opponent" is the mean rating (geometric-mean strength)
        # of the whole active pool, independent of any year filter.
        self._avg_rating = (sum(ratings.get(k, BASE) for k in albums) / len(albums)
                            if albums else BASE)
        records = {k: [0, 0] for k in albums}
        for a, b, w in matches:
            for k in (a, b):
                if k in records:
                    records[k][0 if k == w else 1] += 1

        def keep(a: Album) -> bool:
            if year_from is None and year_to is None:
                return True
            y = self.year(a)
            return y is not None and (year_from is None or y >= year_from) \
                and (year_to is None or y <= year_to)

        pool = [a for a in albums.values() if keep(a)]
        pool.sort(key=lambda a: (-ratings.get(a.key, BASE), -a.plays,
                                 a.artist.casefold(), a.album.casefold()))
        quartile_of = {a.key: q for a, q in zip(pool, quartiles(pool))}
        return history, ratings, records, pool, quartile_of

    def _album_json(self, a: Album, ratings, records, quartile_of) -> dict:
        d = a.to_json()
        d["year"] = self.year(a)
        r = ratings.get(a.key, BASE)
        d["rating"] = round(r, 1)
        d["score"] = round(score(r, self._avg_rating), 2)
        d["wins"], d["losses"] = records.get(a.key, [0, 0])
        d["quartile"] = quartile_of.get(a.key)
        return d

    # -- API -----------------------------------------------------------------
    def state(self, year_from: int | None = None, year_to: int | None = None) -> dict:
        with self.lock:
            history, ratings, records, pool, quartile_of = self._snapshot(year_from, year_to)
            rows = []
            for i, a in enumerate(pool, 1):
                d = self._album_json(a, ratings, records, quartile_of)
                d["rank"] = i
                rows.append(d)
            bounds = {}
            for q in range(1, 5):
                rs = [d["score"] for d in rows if d["quartile"] == q]
                if rs:
                    bounds[q] = [min(rs), max(rs)]
            removed = self.store.removed()
            removed_keys = {r["key"] for r in removed}
            active_albums = [a for k, a in self.albums().items() if k not in removed_keys]
            all_years = [y for y in (self.year(a) for a in active_albums) if y]
            return {
                "albums": rows,
                "pool_size": len(active_albums),
                "removed": removed,
                "decided_at": [m["decided_at"] for m in history],  # for "today" in local time
                "model": {"name": self.model.name, "description": self.model.description},
                "min_plays": self.min_plays,
                "quartiles": {"sizes": {q: sum(1 for d in rows if d["quartile"] == q)
                                        for q in range(1, 5)},
                              "scores": bounds},
                "years": {
                    "min": min(all_years, default=None), "max": max(all_years, default=None),
                    "known": len(all_years),
                    "pending": self.fetcher.pending if self.fetcher else 0,
                    "fetching": bool(self.fetcher and self.fetcher.running),
                },
                "total_matchups": len(history),
                "recent": history[::-1][:15],
            }

    def next_pair(self, quartile: int | None = None, year_from: int | None = None,
                  year_to: int | None = None) -> dict:
        with self.lock:
            history, ratings, records, pool, quartile_of = self._snapshot(year_from, year_to)
            groups: dict[int, list[Album]] = {}
            for a in pool:
                groups.setdefault(quartile_of[a.key], []).append(a)
            eligible = [q for q, g in groups.items() if len(g) >= 2]
            if quartile is not None:
                eligible = [q for q in eligible if q == quartile]
            if not eligible:
                raise LookupError("Not enough albums for a matchup with these filters.")
            q = self.rng.choice(eligible)
            group = groups[q]

            games: dict[str, int] = {}
            for m in history:
                for k in (m["album_a"], m["album_b"]):
                    games[k] = games.get(k, 0) + 1
            recent_pairs = {frozenset((m["album_a"], m["album_b"]))
                            for m in history[-RECENT_PAIR_WINDOW:]}

            # Random, nudged toward albums that have been in fewer matchups.
            weights = [1.0 / (1 + games.get(a.key, 0)) for a in group]
            for _ in range(20):
                a = self.rng.choices(group, weights)[0]
                b = self.rng.choice([x for x in group if x.key != a.key])
                if frozenset((a.key, b.key)) not in recent_pairs:
                    break
            if self.rng.random() < 0.5:
                a, b = b, a
            pair_id = secrets.token_hex(8)
            self._issued[pair_id] = {"a": a, "b": b, "quartile": q}
            while len(self._issued) > ISSUED_PAIRS_KEPT:
                self._issued.popitem(last=False)
            return {"pair_id": pair_id, "quartile": q,
                    "a": self._album_json(a, ratings, records, quartile_of),
                    "b": self._album_json(b, ratings, records, quartile_of)}

    def vote(self, pair_id: str, winner: str) -> dict:
        """Record a pick for a pair this server drew (so both albums are
        guaranteed to have shared a quartile when shown)."""
        with self.lock:
            pair = self._issued.pop(pair_id, None)
            if pair is None:
                raise ValueError("Unknown or already-used matchup; draw a new one")
            a, b = pair["a"], pair["b"]
            if self.store.removed_keys() & {a.key, b.key}:
                raise ValueError("One of these albums was removed; draw a new matchup")
            if winner not in (a.key, b.key):
                self._issued[pair_id] = pair
                raise ValueError("Winner must be one of the two albums")
            return self.store.record(a.to_json(), b.to_json(), winner, pair["quartile"])

    def remove_album(self, key: str) -> dict:
        with self.lock:
            a = self.albums().get(key)
            if a is None:
                raise ValueError("Unknown album")
            return self.store.remove_album(key, a.artist, a.album)

    def restore_album(self, key: str) -> bool:
        with self.lock:
            return self.store.restore_album(key)

    def undo(self) -> dict | None:
        with self.lock:
            return self.store.undo_last()

    def export_csv(self) -> str:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=COLUMNS)
        w.writeheader()
        for m in self.store.all():
            w.writerow(m)
        return buf.getvalue()


def _years(query: str) -> tuple[int | None, int | None]:
    qs = parse_qs(query)

    def num(name):
        v = qs.get(name, [""])[0]
        return int(v) if v.isdigit() and len(v) == 4 else None
    return num("year_from"), num("year_to")


def make_handler(ranker: Ranker):
    class Handler(BaseHTTPRequestHandler):
        server_version = "AlbumRanker/1.0"

        def log_message(self, fmt, *args):  # quieter console
            if not self.path.startswith("/api/state"):
                super().log_message(fmt, *args)

        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status: int = 200):
            self._send(status, json.dumps(obj).encode(), "application/json; charset=utf-8")

        def _error(self, status: int, msg: str):
            self._json({"error": msg}, status)

        def do_GET(self):
            url = urlparse(self.path)
            try:
                if url.path in ("/", "/index.html"):
                    self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                elif url.path == "/api/state":
                    self._json(ranker.state(*_years(url.query)))
                elif url.path == "/api/next":
                    q = parse_qs(url.query).get("quartile", [""])[0]
                    self._json(ranker.next_pair(int(q) if q in ("1", "2", "3", "4") else None,
                                                *_years(url.query)))
                elif url.path == "/api/matchups.csv":
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
                    self._send(200, ranker.export_csv().encode(), "text/csv; charset=utf-8",
                               {"Content-Disposition": f'attachment; filename="matchups-{stamp}.csv"'})
                else:
                    self._error(404, "Not found")
            except LookupError as exc:
                self._error(409, str(exc))

        def do_POST(self):
            url = urlparse(self.path)
            # Reject cross-site form posts; the page always sends JSON.
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._error(415, "Send JSON")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._error(400, "Bad JSON")
            try:
                if url.path == "/api/vote":
                    m = ranker.vote(str(body.get("pair_id")), str(body.get("winner")))
                    self._json({"matchup": m})
                elif url.path == "/api/remove":
                    self._json({"removed": ranker.remove_album(str(body.get("key")))})
                elif url.path == "/api/restore":
                    self._json({"restored": ranker.restore_album(str(body.get("key")))})
                elif url.path == "/api/undo":
                    self._json({"undone": ranker.undo()})
                else:
                    self._error(404, "Not found")
            except ValueError as exc:
                self._error(400, str(exc))

    return Handler


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    p = argparse.ArgumentParser(description="Rank albums with head-to-head matchups.")
    p.add_argument("--listens", type=Path, default=root / "data" / "listens.db",
                   help="exporter database (default: data/listens.db)")
    p.add_argument("--matchups", type=Path, default=root / "data" / "matchups.db",
                   help="where decisions are stored (default: data/matchups.db)")
    p.add_argument("--min-plays", type=int, default=50,
                   help="listens an album needs to join the pool (default: 50)")
    p.add_argument("--model", choices=sorted(MODELS), default="bt",
                   help="rating model (default: bt = Bradley-Terry)")
    p.add_argument("--meta", type=Path, default=root / "data" / "album_meta.db",
                   help="release-year cache (default: data/album_meta.db)")
    p.add_argument("--no-fetch", action="store_true",
                   help="don't look up missing release years on MusicBrainz")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = p.parse_args(argv)

    if not args.listens.exists():
        p.error(f"{args.listens} not found. Run listenbrainz_export.py first.")
    years = YearCache(args.meta)
    ranker = Ranker(args.listens, MatchupStore(args.matchups), get_model(args.model),
                    args.min_plays, years)
    n = len(ranker.albums())
    if not args.no_fetch:
        ranker.fetcher = YearFetcher(years)
        mbids = [a.release_mbid for a in ranker.albums().values() if a.release_mbid]
        ranker.fetcher.start(mbids)
        if ranker.fetcher.pending:
            print(f"Looking up {ranker.fetcher.pending} release years on MusicBrainz "
                  f"in the background (about {ranker.fetcher.pending * 1.2 / 60:.0f} min).")
    print(f"{n} albums with at least {args.min_plays} listens. Model: {ranker.model.description}")
    print(f"Matchups are saved to {args.matchups}")

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(ranker))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Open {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0
