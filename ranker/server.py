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
import threading
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .albums import Album, load_albums
from .models import MODELS, RatingModel, get_model
from .store import COLUMNS, MatchupStore

STATIC = Path(__file__).resolve().parent / "static"
RECENT_PAIR_WINDOW = 30  # avoid re-showing a pair judged in the last N matchups


class Ranker:
    """Album pool + matchup store + rating model. Thread-safe via one lock."""

    def __init__(self, listens_db: Path, store: MatchupStore, model: RatingModel,
                 min_plays: int = 50, rng: random.Random | None = None):
        self.listens_db = listens_db
        self.store = store
        self.model = model
        self.min_plays = min_plays
        self.rng = rng or random.Random()
        self.lock = threading.Lock()
        self._albums: dict[str, Album] = {}
        self._mtime: float | None = None

    # -- album pool, reloaded when the exporter updates listens.db ----------
    def albums(self) -> dict[str, Album]:
        mtime = self.listens_db.stat().st_mtime
        if mtime != self._mtime:
            self._albums = {a.key: a for a in load_albums(self.listens_db, self.min_plays)}
            self._mtime = mtime
        return self._albums

    # -- ratings -------------------------------------------------------------
    def state(self) -> dict:
        with self.lock:
            albums = self.albums()
            history = self.store.all()
            # Matchups whose albums later fell out of the pool still count for
            # the albums that remain; the model simply rates the absent ones too.
            matches = [(m["album_a"], m["album_b"], m["winner"]) for m in history]
            ratings = self.model.rate(albums.keys(), matches)
            record = {k: [0, 0] for k in albums}
            for a, b, w in matches:
                for k in (a, b):
                    if k in record:
                        record[k][0 if k == w else 1] += 1
            rows = []
            for k, alb in albums.items():
                d = alb.to_json()
                d["rating"] = round(ratings.get(k, 1500.0), 1)
                d["wins"], d["losses"] = record[k]
                rows.append(d)
            rows.sort(key=lambda d: (-d["rating"], -(d["wins"] + d["losses"]), -d["plays"]))
            for i, d in enumerate(rows, 1):
                d["rank"] = i
            sizes = {q: sum(1 for a in albums.values() if a.quartile == q) for q in range(1, 5)}
            bounds = {}
            for q in range(1, 5):
                plays = [a.plays for a in albums.values() if a.quartile == q]
                if plays:
                    bounds[q] = [min(plays), max(plays)]
            return {
                "albums": rows,
                "decided_at": [m["decided_at"] for m in history],  # for "today" in local time
                "model": {"name": self.model.name, "description": self.model.description},
                "min_plays": self.min_plays,
                "quartiles": {"sizes": sizes, "plays": bounds},
                "total_matchups": len(matches),
                "recent": self.store.recent(15),
            }

    # -- pairing -------------------------------------------------------------
    def next_pair(self, quartile: int | None = None) -> dict:
        with self.lock:
            albums = self.albums()
            groups: dict[int, list[Album]] = {}
            for a in albums.values():
                groups.setdefault(a.quartile, []).append(a)
            eligible = [q for q, g in groups.items() if len(g) >= 2]
            if quartile is not None:
                eligible = [q for q in eligible if q == quartile]
            if not eligible:
                raise LookupError("Not enough albums for a matchup. Lower --min-plays?")
            q = self.rng.choice(eligible)
            group = groups[q]

            history = self.store.all()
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
            return {"quartile": q, "a": a.to_json(), "b": b.to_json()}

    # -- voting --------------------------------------------------------------
    def vote(self, a_key: str, b_key: str, winner: str) -> dict:
        with self.lock:
            albums = self.albums()
            a, b = albums.get(a_key), albums.get(b_key)
            if a is None or b is None:
                raise ValueError("Unknown album")
            if a_key == b_key or winner not in (a_key, b_key):
                raise ValueError("Winner must be one of the two albums")
            if a.quartile != b.quartile:
                raise ValueError("Albums are not in the same quartile")
            return self.store.record(a.to_json(), b.to_json(), winner, a.quartile)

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
                    self._json(ranker.state())
                elif url.path == "/api/next":
                    q = parse_qs(url.query).get("quartile", [""])[0]
                    self._json(ranker.next_pair(int(q) if q in ("1", "2", "3", "4") else None))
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
                    m = ranker.vote(str(body.get("a")), str(body.get("b")), str(body.get("winner")))
                    self._json({"matchup": m})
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
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = p.parse_args(argv)

    if not args.listens.exists():
        p.error(f"{args.listens} not found. Run listenbrainz_export.py first.")
    ranker = Ranker(args.listens, MatchupStore(args.matchups), get_model(args.model),
                    args.min_plays)
    n = len(ranker.albums())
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
