"""Offline tests for the sync logic, using a fake Last.fm client."""

import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lastfm_export as lf  # noqa: E402


def make_track(uts, name):
    return {
        "date": {"uts": str(uts)},
        "artist": {"#text": "Artist", "mbid": ""},
        "album": {"#text": "Album", "mbid": ""},
        "name": name,
        "mbid": "",
        "url": f"https://www.last.fm/music/Artist/_/{name}",
    }


class FakeClient:
    """Mimics user.getRecentTracks over an in-memory history (inclusive from/to)."""

    def __init__(self, history, fail_after=None):
        self.history = history  # list of (uts, name)
        self.calls = 0
        self.fail_after = fail_after

    def recent_tracks(self, from_uts=None, to_uts=None, page=1):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise lf.LastfmError("simulated outage")
        items = [h for h in self.history
                 if (from_uts is None or h[0] >= from_uts)
                 and (to_uts is None or h[0] <= to_uts)]
        items.sort(key=lambda h: -h[0])
        page_items = items[(page - 1) * lf.PAGE_SIZE: page * lf.PAGE_SIZE]
        return [lf.parse_track(make_track(u, n)) for u, n in page_items], len(items)


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM scrobbles").fetchone()[0]


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(lf.SCHEMA)
        # 1,000 scrobbles plus a burst of 250 sharing one timestamp.
        self.history = [(1_000_000 + i * 60, f"t{i}") for i in range(1000)]
        self.history += [(1_020_000, f"burst{i}") for i in range(250)]

    def test_full_download(self):
        lf.sync(FakeClient(self.history), self.conn)
        self.assertEqual(count(self.conn), len(self.history))

    def test_resume_after_failure(self):
        with self.assertRaises(lf.LastfmError):
            lf.sync(FakeClient(self.history, fail_after=2), self.conn)
        partial = count(self.conn)
        self.assertTrue(0 < partial < len(self.history))
        lf.sync(FakeClient(self.history), self.conn)
        self.assertEqual(count(self.conn), len(self.history))

    def test_incremental(self):
        lf.sync(FakeClient(self.history), self.conn)
        newer = self.history + [(2_000_000 + i, f"new{i}") for i in range(450)]
        client = FakeClient(newer)
        lf.sync(client, self.conn)
        self.assertEqual(count(self.conn), len(newer))
        self.assertLessEqual(client.calls, 4)

    def test_csv(self):
        import tempfile
        lf.sync(FakeClient(self.history), self.conn)
        with tempfile.TemporaryDirectory() as d:
            n = lf.export_csv(self.conn, Path(d) / "out.csv")
            self.assertEqual(n, len(self.history))
            header = (Path(d) / "out.csv").read_text().splitlines()[0]
            self.assertEqual(header, ",".join(lf.CSV_COLUMNS))

    def test_parse_skips_now_playing_shape(self):
        row = lf.parse_track(make_track(1_700_000_000, "x"))
        self.assertEqual(row["played_at"], "2023-11-14T22:13:20Z")


if __name__ == "__main__":
    unittest.main()
