"""Tests for the weekly charts: weeks, scores, movement, records, page output."""

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import listenbrainz_export as lb  # noqa: E402
from charts.engine import build_charts, chart_week, last_thursday, norm, song_title_key  # noqa: E402
from charts.server import Charts, standalone  # noqa: E402

UTC = timezone.utc
W0 = date(2024, 1, 4)  # a Thursday


def week(n):
    return W0 + timedelta(days=7 * n)


class ChartsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "listens.db"
        self.meta = Path(self.tmp.name) / "album_meta.db"
        self.rows, self.tick = [], 0

    def play(self, day, track, artist="Artist", album="Album", n=1, mbid=None, hour=12):
        for _ in range(n):
            self.tick += 1
            t = datetime(day.year, day.month, day.day, hour, tzinfo=UTC) + timedelta(seconds=self.tick)
            self.rows.append(dict(uts=int(t.timestamp()), played_at="x", artist=artist, album=album, track=track,
                                  duration_ms=None, recording_mbid=None, release_mbid=mbid, artist_mbids=None,
                                  recording_msid=None, source=None))

    def build(self):
        conn = lb.open_db(self.db)
        lb.insert_rows(conn, self.rows)
        conn.close()
        return build_charts(self.db, self.meta, UTC)

    def chart(self, out, day, kind="songs"):
        rows = out["charts"][kind][out["weeks"].index(day.isoformat())]
        return [(out["items"][kind][i]["title"], s, n, p) for i, s, n, p in rows]

    def test_week_boundaries(self):
        self.assertEqual(chart_week(W0), W0)
        self.assertEqual(chart_week(W0 + timedelta(days=1)), week(1))
        self.assertEqual(last_thursday(W0 + timedelta(days=6)), W0)
        self.assertEqual(last_thursday(W0), W0)

    def test_week_turns_over_at_9pm_pacific(self):
        for i in range(8):
            self.play(week(i), "filler")
        # 2024-02-22 is in winter time, 2024-07-04 in summer time.
        for closes, utc_hour in ((week(7), 5), (week(26), 4)):
            turnover = datetime(closes.year, closes.month, closes.day, tzinfo=UTC) + timedelta(days=1, hours=utc_hour)
            for name, t in (("before", turnover - timedelta(seconds=1)), ("after", turnover)):
                self.play(closes, f"{name} {utc_hour}")
                self.rows[-1]["uts"] = int(t.timestamp())
        self.play(week(28), "x")
        out = self.build()
        for closes, utc_hour in ((week(7), 5), (week(26), 4)):
            this = {t: n for t, _, n, _ in self.chart(out, closes)}
            following = {t: n for t, _, n, _ in self.chart(out, closes + timedelta(days=7))}
            self.assertEqual(this[f"before {utc_hour}"], 1)
            self.assertNotIn(f"after {utc_hour}", this)
            self.assertEqual(following[f"after {utc_hour}"], 1)

    def test_first_and_last_chart(self):
        self.play(W0, "a")
        self.play(week(8), "a")  # Thursday itself: that week isn't finished
        self.assertEqual(self.build()["weeks"], [week(6).isoformat(), week(7).isoformat()])
        self.play(week(8) + timedelta(days=1), "a")
        self.assertEqual(self.build()["weeks"][-1], week(8).isoformat())

    def test_score_decays(self):
        for i in range(8):
            self.play(week(i), "steady", n=10)
        self.play(week(8) + timedelta(days=1), "x")
        out = self.build()
        self.assertEqual(self.chart(out, week(7))[0], ("steady", 31.9, 10, 1))
        self.assertEqual(self.chart(out, week(8))[0][1:3], (23.3, 0))

    def test_new_release_falls_back_unless_plays_hold_up(self):
        for i in range(7):
            self.play(week(i), "filler")
        self.play(week(7), "fades", n=20)
        self.play(week(8), "fades", n=9)
        self.play(week(7), "holds", n=20)
        self.play(week(8), "holds", n=11)
        self.play(week(8) + timedelta(days=1), "x")
        out = self.build()
        first, second = ({t: s for t, s, *_ in self.chart(out, week(w))} for w in (7, 8))
        self.assertLess(second["fades"], first["fades"])
        self.assertGreater(second["holds"], first["holds"])

    def test_every_artist_named_has_an_item(self):
        for i in range(8):
            for n in range(16):  # sixteen artists for fifteen places
                self.play(week(i), f"song {n}", artist=f"Artist {n}", album=f"Album {n}", n=20 - n)
        items = self.build()["items"]
        named = {it["artist"] for kind in ("songs", "albums") for it in items[kind]}
        self.assertEqual(len(named), 16)
        self.assertLessEqual(named, {it["title"] for it in items["artists"]})

    def test_movement(self):
        for i in range(6):
            self.play(week(i), "old", n=2)
        self.play(week(7), "hit", n=30)
        self.play(week(20), "old")
        self.play(week(20) + timedelta(days=1), "x")
        out = self.build()
        self.assertEqual([r[0::3] for r in self.chart(out, week(7))], [("hit", "NEW"), ("old", 1)])
        self.assertEqual(self.chart(out, week(20))[0][3], "RE")

    def test_spellings_merge(self):
        self.assertEqual(norm("Travi$ Scott"), norm("Travis Scott"))
        self.assertEqual(norm("Beyoncé"), norm("BEYONCE"))
        self.assertEqual(song_title_key("Luther (with SZA)"), song_title_key("luther"))
        self.assertEqual(song_title_key("LOVE. FEAT. ZACARI."), song_title_key("LOVE."))
        self.assertNotEqual(song_title_key("CUFF IT - WETTER REMIX"), song_title_key("CUFF IT"))
        self.assertNotEqual(norm("÷"), norm("+"))

    def test_records_and_number_ones(self):
        for i in range(9):
            self.play(week(i), "a", artist="X", n=5)
            self.play(week(i), "b", artist="X", n=4)
            self.play(week(i), "c", artist="Y", n=3)
        self.play(week(8) + timedelta(days=1), "a", artist="X")
        out = self.build()
        rec = {(r["title"], r["note"]): r for r in out["records"]}
        top = lambda t, n: rec[(t, n)]["rows"][0][1:]
        self.assertEqual(top("Most weeks at #1", "Songs"), [3, None])
        self.assertEqual(top("Longest sweep from #1 down", "Consecutive songs by one artist"), [2, 0])
        self.assertEqual(top("Most total song weeks", "Every charting song, added up"), [6, None])
        self.assertEqual(out["number_ones"]["songs"][0]["weeks"], 3)

    def test_months_periods_and_partial_month(self):
        self.play(date(2024, 1, 10), "a", artist="X", n=3)
        self.play(date(2024, 2, 10), "a", artist="X", n=3)
        self.play(date(2024, 4, 10), "b", artist="Y", n=2)
        out = self.build()
        self.assertEqual([(m["month"], m["partial"], m["songs"]["nth"]) for m in out["months"]],
                         [("2024-01", False, 1), ("2024-02", False, 2), ("2024-04", True, None)])
        q2 = next(p for p in out["periods"] if p["label"] == "Q2 2024")
        self.assertEqual([r[1] for r in q2["rows"]], [6, 2])  # includes Q1

    def test_release_years(self):
        self.play(W0, "a", album="One", mbid="m1", n=2)
        self.play(W0, "b", album="Two", n=1)
        self.assertEqual(self.build()["release_years"], [])
        conn = sqlite3.connect(self.meta)
        conn.execute("CREATE TABLE release_meta (release_mbid TEXT, year INTEGER)")
        conn.execute("INSERT INTO release_meta VALUES ('m1', 2001)")
        conn.execute("CREATE TABLE manual_years (album_key TEXT, year INTEGER)")
        conn.execute("INSERT INTO manual_years VALUES ('artist\u241ftwo', 1999)")
        conn.commit()
        conn.close()
        out = build_charts(self.db, self.meta, UTC)
        self.assertEqual([(y["year"], y["rows"][0][1]) for y in out["release_years"]], [(2001, 2), (1999, 1)])

    def test_empty_database(self):
        out = self.build()
        self.assertEqual((out["weeks"], out["months"], out["periods"]), ([], [], []))

    def test_standalone_page_escapes_titles(self):
        self.play(W0, "</script><script>alert(1)</script>")
        self.build()
        page = standalone(Charts(self.db, self.meta))
        self.assertNotIn("<script>alert(1)", page)
        body = page.split('type="application/json">')[1].split("</script>")[0]
        self.assertEqual(json.loads(body)["listens"], 1)


if __name__ == "__main__":
    unittest.main()
