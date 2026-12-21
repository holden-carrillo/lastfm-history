"""Offline tests for the sync logic, using a fake ListenBrainz client."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import listenbrainz_export as lb  # noqa: E402


def make_listen(uts, name):
    return {
        "listened_at": uts,
        "recording_msid": f"msid-{name}",
        "track_metadata": {
            "artist_name": "Artist",
            "release_name": "Album",
            "track_name": name,
            "additional_info": {"duration_ms": 200000, "music_service_name": "Spotify"},
            "mbid_mapping": {"recording_mbid": f"rec-{name}", "artist_mbids": ["a1", "a2"]},
        },
    }


class FakeClient:
    """Mimics GET /user/<name>/listens: max_ts exclusive, newest first."""

    user = "tester"

    def __init__(self, history, fail_after=None):
        self.history = history  # list of (uts, name)
        self.calls = 0
        self.fail_after = fail_after

    def listen_count(self):
        return len(self.history)

    def listens(self, max_ts=None):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise lb.ListenBrainzError("simulated outage")
        items = [h for h in self.history if max_ts is None or h[0] < max_ts]
        items.sort(key=lambda h: -h[0])
        return [lb.parse_listen(make_listen(u, n)) for u, n in items[:lb.PAGE_SIZE]]


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM listens").fetchone()[0]


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(lb.SCHEMA)
        # 5,000 listens, plus a burst of 30 sharing one timestamp placed so it
        # straddles a page boundary.
        self.history = [(1_000_000 + i * 60, f"t{i}") for i in range(5000)]
        boundary_ts = sorted((h[0] for h in self.history), reverse=True)[lb.PAGE_SIZE - 10]
        self.history += [(boundary_ts, f"burst{i}") for i in range(30)]

    def test_full_download(self):
        lb.sync(FakeClient(self.history), self.conn)
        self.assertEqual(count(self.conn), len(self.history))

    def test_resume_after_failure(self):
        with self.assertRaises(lb.ListenBrainzError):
            lb.sync(FakeClient(self.history, fail_after=2), self.conn)
        partial = count(self.conn)
        self.assertTrue(0 < partial < len(self.history))
        lb.sync(FakeClient(self.history), self.conn)
        self.assertEqual(count(self.conn), len(self.history))

    def test_incremental(self):
        lb.sync(FakeClient(self.history), self.conn)
        newer = self.history + [(2_000_000 + i, f"new{i}") for i in range(1500)]
        client = FakeClient(newer)
        lb.sync(client, self.conn)
        self.assertEqual(count(self.conn), len(newer))
        self.assertLessEqual(client.calls, 3)

    def test_csv(self):
        lb.sync(FakeClient(self.history), self.conn)
        with tempfile.TemporaryDirectory() as d:
            n = lb.export_csv(self.conn, Path(d) / "out.csv")
            self.assertEqual(n, len(self.history))
            header = (Path(d) / "out.csv").read_text().splitlines()[0]
            self.assertEqual(header, ",".join(lb.COLUMNS))

    def test_parse_listen(self):
        row = lb.parse_listen(make_listen(1_700_000_000, "x"))
        self.assertEqual(row["played_at"], "2023-11-14T22:13:20Z")
        self.assertEqual(row["artist_mbids"], "a1;a2")
        self.assertEqual(row["recording_mbid"], "rec-x")
        self.assertEqual(row["source"], "Spotify")
        self.assertEqual(row["duration_ms"], 200000)


if __name__ == "__main__":
    unittest.main()
