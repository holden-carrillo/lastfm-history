"""Turn the exporter's listens into weekly charts.

A chart week runs from Thursday 9 PM to the next Thursday 8:59 PM Pacific, so
it opens when new albums come out (midnight Friday, Eastern), and is dated by
the Thursday it closes on. An item's score is a decayed play count over twelve weeks: this
week in full, last week at half, then a slow fade (see WEIGHTS).

The big first drop is what lets a new release fall back in its second week: a
score only rises if plays stay above (1 - second weight) of the week before.
The long tail keeps the charts from jumping around.

Everything the page shows is computed here, in one pass over listens.db.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, tzinfo
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

# Newest week first, in hundredths so scores stay exact integers until display.
WEIGHTS = (100, 50, 42, 35, 30, 25, 20, 17, 14, 12, 10, 8)
WARMUP_WEEKS = 6  # history needed before the first chart; older weeks count once they exist
SIZES = {"songs": 25, "artists": 15, "albums": 20}
THURSDAY = 3
# 9 PM Pacific is midnight Eastern all year, so a chart day is an Eastern date.
CHART_TZ = ZoneInfo("America/New_York")
RECORD_ROWS = 10
PERIOD_ROWS = 25
WEEK = timedelta(days=7)

_FEAT = re.compile(r"\s*[(\[](?:feat|ft|featuring|with)\b[^)\]]*[)\]]|\s+(?:feat|ft)\. .*$", re.I)
_YEAR_SEP = "\u241f"  # separator the ranker uses in album_meta.db keys


@lru_cache(maxsize=None)
def norm(text: str) -> str:
    """Fold case, accents, punctuation and "Travi$"-style dollar signs."""
    s = unicodedata.normalize("NFKD", text.replace("$", "s")).casefold()
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[\W_]", "", s) or text.strip()


@lru_cache(maxsize=None)
def song_title_key(track: str) -> str:
    """Title without its featured-artist credit, which services write differently."""
    return norm(_FEAT.sub("", track).strip() or track)


def last_thursday(d: date) -> date:
    return d - timedelta(days=(d.weekday() - THURSDAY) % 7)


def chart_week(d: date) -> date:
    """The Thursday that closes the chart week containing chart day `d`."""
    return d + timedelta(days=(THURSDAY - d.weekday()) % 7)


class Library:
    """Listens grouped into songs, artists and albums."""

    def __init__(self, db_path: Path, tz: tzinfo | None = None):
        self.days: list[tuple[date, dict]] = []  # calendar date in `tz`, for months and years
        self.chart_days: list[date] = []  # same order as `days`
        names = {k: defaultdict(Counter) for k in SIZES}
        mbids: dict[tuple, Counter] = defaultdict(Counter)
        self.total = {k: Counter() for k in SIZES}
        self.song_albums: dict[tuple, Counter] = defaultdict(Counter)
        self.artist_albums: dict[tuple, Counter] = defaultdict(Counter)
        self.last: datetime | None = None
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for uts, artist, album, track, mbid in conn.execute(
                    "SELECT uts, artist, album, track, release_mbid FROM listens ORDER BY uts"):
                self.last = datetime.fromtimestamp(uts, tz)
                a = (norm(artist),)
                item = {"songs": (*a, song_title_key(track)), "artists": a}
                names["artists"][a][artist.strip()] += 1
                names["songs"][item["songs"]][track.strip()] += 1
                if album and album.strip():
                    al = item["albums"] = (*a, norm(album))
                    names["albums"][al][album.strip()] += 1
                    self.song_albums[item["songs"]][al] += 1
                    self.artist_albums[a][al] += 1
                    if mbid:
                        mbids[al][mbid] += 1
                for kind, key in item.items():
                    self.total[kind][key] += 1
                self.days.append((self.last.date(), item))
                self.chart_days.append(datetime.fromtimestamp(uts, CHART_TZ).date())
        finally:
            conn.close()
        self.names = {k: {key: c.most_common(1)[0][0] for key, c in m.items()}
                      for k, m in names.items()}
        self.mbid = {al: c.most_common(1)[0][0] for al, c in mbids.items()}
        self.all_mbids = {al: [m for m, _ in c.most_common()] for al, c in mbids.items()}

    def main_album(self, kind: str, key: tuple) -> tuple | None:
        if kind == "albums":
            return key
        c = (self.song_albums if kind == "songs" else self.artist_albums).get(key)
        return c.most_common(1)[0][0] if c else None

    def describe(self, kind: str, key: tuple) -> dict:
        al = self.main_album(kind, key)
        d = {"title": self.names[kind][key], "plays": self.total[kind][key],
             "mbid": self.mbid.get(al) if al else None}
        if kind != "artists":
            d["artist"] = self.names["artists"][key[:1]]
        if kind == "songs" and al:
            d["album"] = self.names["albums"][al]
        return d


class Builder:
    """Builds the JSON the page renders. Items are referenced by index."""

    def __init__(self, lib: Library, years: dict[tuple, int] | None = None):
        self.lib = lib
        self.years = years or {}
        self.items = {k: [] for k in SIZES}
        self._index = {k: {} for k in SIZES}

    def ref(self, kind: str, key: tuple) -> int:
        idx = self._index[kind]
        if key not in idx:
            idx[key] = len(self.items[kind])
            self.items[kind].append(self.lib.describe(kind, key))
        return idx[key]

    # -- weekly charts -------------------------------------------------------
    def weekly(self) -> tuple[list[date], dict[str, list[list[tuple]]]]:
        """Chart dates, and per kind a list of charts of (key, score, plays, previous rank).

        The first chart needs WARMUP_WEEKS of history; the last is the latest
        week the export covers to its end. Previous rank is an int, "NEW" for a
        first appearance or "RE" for a return.
        """
        if not self.lib.days:
            return [], {k: [] for k in SIZES}
        per_week = {k: defaultdict(Counter) for k in SIZES}
        for d, (_, item) in zip(self.lib.chart_days, self.lib.days):
            w = chart_week(d)
            for kind, key in item.items():
                per_week[kind][w][key] += 1
        # The export must reach past Thursday 9 PM for that week to be complete.
        end = last_thursday(self.lib.chart_days[-1] - timedelta(days=1))
        # The day of the first listen may be partial, so start with the next full week.
        first = chart_week(self.lib.chart_days[0]) + WARMUP_WEEKS * WEEK
        weeks = []
        while first <= end:
            weeks.append(first)
            first += WEEK
        charts = {}
        for kind, size in SIZES.items():
            total, names = self.lib.total[kind], self.lib.names[kind]
            seen, prev, out = set(), {}, []
            for w in weeks:
                scores, counts = Counter(), per_week[kind]
                for i, weight in enumerate(WEIGHTS):
                    for key, n in counts[w - i * WEEK].items():
                        scores[key] += weight * n
                now = counts[w]
                top = sorted(scores, key=lambda k: (-scores[k], -now[k], -total[k], names[k], k))[:size]
                out.append([(k, scores[k] / 100, now[k],
                             prev.get(k) or ("RE" if k in seen else "NEW")) for k in top])
                prev = {k: i for i, k in enumerate(top, 1)}
                seen.update(top)
            charts[kind] = out
        return weeks, charts

    # -- summaries -----------------------------------------------------------
    def months(self) -> list[dict]:
        """Most played album, song and artist of each complete calendar month."""
        by = defaultdict(lambda: {k: Counter() for k in SIZES})
        for d, item in self.lib.days:
            for kind, key in item.items():
                by[(d.year, d.month)][kind][key] += 1
        wins, out = Counter(), []
        now = (self.lib.last.year, self.lib.last.month) if self.lib.days else None
        for ym in sorted(by):
            row = {"month": f"{ym[0]}-{ym[1]:02d}", "partial": ym == now}
            for kind in SIZES:
                if not by[ym][kind]:
                    continue
                key, plays = self._top(kind, by[ym][kind], 1)[0]
                if not row["partial"]:
                    wins[(kind, key[0])] += 1
                row[kind] = {"item": self.ref(kind, key), "plays": plays,
                             "nth": wins[(kind, key[0])] if not row["partial"] else None}
            out.append(row)
        return out

    def _top(self, kind: str, counts: Counter, n: int) -> list[tuple]:
        total, names = self.lib.total[kind], self.lib.names[kind]
        return sorted(counts.items(), key=lambda kv: (-kv[1], -total[kv[0]], names[kv[0]]))[:n]

    def periods(self) -> list[dict]:
        """Artist rankings per quarter (rolling six months), per year and all time."""
        quarters, years, everything = defaultdict(Counter), defaultdict(Counter), Counter()
        for d, item in self.lib.days:
            a = item["artists"]
            quarters[d.year * 4 + (d.month - 1) // 3][a] += 1
            years[d.year][a] += 1
            everything[a] += 1
        groups = {"quarter": [], "year": [], "all": []}
        qs = sorted(quarters)
        for q in range(qs[0] + 1, qs[-1] + 1) if qs else ():
            groups["quarter"].append((f"Q{q % 4 + 1} {q // 4}", quarters[q] + quarters[q - 1]))
        groups["year"] = [(str(y), years[y]) for y in sorted(years)]
        if everything:
            groups["all"] = [("All time", everything)]
        out = []
        for group, entries in groups.items():
            prev, seen = {}, set()
            for i, (label, counts) in enumerate(entries):
                top = self._top("artists", counts, PERIOD_ROWS)
                rows = [[self.ref("artists", k), n,
                         None if i == 0 else prev.get(k) or ("RE" if k in seen else "NEW")]
                        for k, n in top]
                prev = {k: r for r, (k, _) in enumerate(top, 1)}
                seen.update(prev)
                out.append({"group": group, "label": label, "rows": rows})
        return out

    def by_release_year(self) -> list[dict]:
        """Most played songs grouped by the release year of the album they're on."""
        by = defaultdict(Counter)
        for key, plays in self.lib.total["songs"].items():
            y = self.years.get(self.lib.main_album("songs", key))
            if y:
                by[y][key] = plays
        return [{"year": y, "rows": [[self.ref("songs", k), n]
                                     for k, n in self._top("songs", by[y], PERIOD_ROWS)]}
                for y in sorted(by, reverse=True)]

    def number_ones(self, weeks, charts) -> dict[str, list[dict]]:
        """Runs at #1, oldest first: item, first week index, length."""
        out = {}
        for kind in SIZES:
            runs = []
            for i, chart in enumerate(charts[kind]):
                if not chart:
                    continue
                r = self.ref(kind, chart[0][0])
                if runs and runs[-1]["item"] == r and runs[-1]["start"] + runs[-1]["weeks"] == i:
                    runs[-1]["weeks"] += 1
                else:
                    runs.append({"item": r, "start": i, "weeks": 1})
            out[kind] = runs
        return out

    def records(self, weeks, charts, ones) -> list[dict]:
        songs, artists, albums = charts["songs"], charts["artists"], charts["albums"]
        rows = RECORD_ROWS

        def table(title, note, kind, entries, unit=None):
            """entries: (key, value, week index or None), best first."""
            return {"title": title, "note": note, "kind": kind, "unit": unit,
                    "rows": [[self.ref(kind, k), v, w] for k, v, w in entries[:rows]]}

        def count(kind, counter):
            return [(k, n, None) for k, n in self._top(kind, counter, rows)]

        def best(values):
            """Highest value per key: values is {key: (value, week)}."""
            return sorted(((k, v, w) for k, (v, w) in values.items()), key=lambda e: (-e[1], e[2]))

        song_ones = Counter(c[0][0] for c in songs if c)
        artist_ones = Counter(c[0][0] for c in artists if c)
        top5, at_once, sweep = defaultdict(set), {}, {}
        for w, chart in enumerate(songs):
            for k, *_ in chart[:5]:
                top5[k[:1]].add(k)
            for a, n in Counter(k[:1] for k, *_ in chart).items():
                if n > at_once.get(a, (0, 0))[0]:
                    at_once[a] = (n, w)
            if chart:
                lead = chart[0][0][:1]
                n = next((i for i, (k, *_) in enumerate(chart) if k[:1] != lead), len(chart))
                if n > sweep.get(lead, (0, 0))[0]:
                    sweep[lead] = (n, w)
        streaks = sorted(((r["item"], r["weeks"], r["start"]) for r in ones["artists"]),
                         key=lambda e: (-e[1], e[2]))[:rows]
        return [
            table("Most weeks at #1", "Songs", "songs", count("songs", song_ones), "wk"),
            table("Most weeks on the chart", "Songs, top 25", "songs",
                  count("songs", Counter(k for c in songs for k, *_ in c)), "wk"),
            table("Most weeks on the chart", "Albums, top 20", "albums",
                  count("albums", Counter(k for c in albums for k, *_ in c)), "wk"),
            table("Biggest album debuts", "Score in its first charting week", "albums",
                  sorted(((k, s, w) for w, c in enumerate(albums) for k, s, _, p in c if p == "NEW"),
                         key=lambda e: (-e[1], e[2]))),
            table("Most #1 songs", "Artists", "artists",
                  count("artists", Counter(k[:1] for k in song_ones))),
            table("Most top 5 songs", "Artists", "artists",
                  count("artists", Counter({a: len(s) for a, s in top5.items()}))),
            table("Most songs charting at once", "Artists, top 25", "artists", best(at_once)),
            table("Longest sweep from #1 down", "Consecutive songs by one artist", "artists", best(sweep)),
            table("Most total song weeks", "Every charting song, added up", "artists",
                  count("artists", Counter(k[:1] for c in songs for k, *_ in c)), "wk"),
            table("Biggest artist weeks", "Highest weekly scores", "artists",
                  sorted(((k, s, w) for w, c in enumerate(artists) for k, s, *_ in c),
                         key=lambda e: (-e[1], e[2]))),
            table("Most weeks as #1 artist", "Artists", "artists",
                  count("artists", artist_ones), "wk"),
            {"title": "Longest #1 artist streaks", "note": "Weeks in a row", "kind": "artists",
             "unit": "wk", "rows": [list(s) for s in streaks]},
        ]

    def build(self) -> dict:
        weeks, charts = self.weekly()
        ones = self.number_ones(weeks, charts)
        out = {
            "weeks": [w.isoformat() for w in weeks],
            "charts": {kind: [[[self.ref(kind, k), s, n, p] for k, s, n, p in c] for c in cs]
                       for kind, cs in charts.items()},
            "number_ones": ones,
            "records": self.records(weeks, charts, ones),
            "months": self.months(),
            "periods": self.periods(),
            "release_years": self.by_release_year(),
            "listens": len(self.lib.days),
            "updated": self.lib.last.date().isoformat() if self.lib.last else None,
        }
        for kind in ("songs", "albums"):  # so every artist name on the page has a page to open
            for key in list(self._index[kind]):
                self.ref("artists", key[:1])
        out["items"] = self.items
        return out


def load_years(meta_path: Path, lib: Library) -> dict[tuple, int]:
    """Release years from the ranker's cache (data/album_meta.db), if there is one."""
    if not meta_path.exists():
        return {}
    conn = sqlite3.connect(f"file:{meta_path}?mode=ro", uri=True)
    try:
        by_mbid = dict(conn.execute("SELECT release_mbid, year FROM release_meta WHERE year IS NOT NULL"))
        manual = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'manual_years'").fetchone():
            for key, year in conn.execute("SELECT album_key, year FROM manual_years"):
                artist, _, album = key.partition(_YEAR_SEP)
                manual[(norm(artist), norm(album))] = year
    except sqlite3.DatabaseError:
        return {}
    finally:
        conn.close()
    years = {}
    for al, mbids in lib.all_mbids.items():
        year = next((by_mbid[m] for m in mbids if m in by_mbid), None)
        if year:
            years[al] = year
    return {**years, **manual}


def build_charts(db_path: Path, meta_path: Path | None = None, tz: tzinfo | None = None) -> dict:
    lib = Library(db_path, tz)
    return Builder(lib, load_years(meta_path, lib) if meta_path else None).build()
