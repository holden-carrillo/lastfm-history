"""Tests for the album ranker: pool, quartiles, models, storage, pairing."""

import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import listenbrainz_export as lb  # noqa: E402
from ranker.albums import album_key, load_albums  # noqa: E402
from ranker.models import BradleyTerry, Elo  # noqa: E402
from ranker.server import Ranker  # noqa: E402
from ranker.store import MatchupStore  # noqa: E402


def make_listens_db(path, plays_by_album):
    conn = lb.open_db(path)
    rows, t = [], 1_600_000_000
    for (artist, album), n in plays_by_album.items():
        for i in range(n):
            t += 1
            rows.append(dict(uts=t, played_at="x", artist=artist if i % 3 else artist.upper(),
                             album=album, track=f"t{i}", duration_ms=None, recording_mbid=None,
                             release_mbid=None, artist_mbids=None, recording_msid=None, source=None))
    lb.insert_rows(conn, rows)
    conn.close()


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()


class AlbumPoolTests(TmpCase):
    def test_threshold_case_merge_and_quartiles(self):
        plays = {(f"Artist {i}", f"Album {i}"): 50 + i * 10 for i in range(8)}
        plays[("Short", "Too Few")] = 49
        plays[("No Album", "")] = 500
        db = self.dir / "l.db"
        make_listens_db(db, plays)
        albums = load_albums(db, 50)
        self.assertEqual(len(albums), 8)  # 49-play and blank-album excluded
        self.assertEqual(albums[0].artist, "Artist 7")  # most common spelling kept
        self.assertEqual(albums[0].plays, 120)  # upper-case variants merged
        self.assertEqual([a.quartile for a in albums], [1, 1, 2, 2, 3, 3, 4, 4])

    def test_album_key_normalises(self):
        self.assertEqual(album_key(" The  Band ", "Music From Big Pink"),
                         album_key("the band", "music from big pink"))


class ModelTests(unittest.TestCase):
    def test_bradley_terry_orders_by_strength(self):
        rng = random.Random(0)
        true = {"a": 3.0, "b": 1.5, "c": 1.0, "d": 0.5}
        matches = []
        for _ in range(2000):
            x, y = rng.sample(list(true), 2)
            w = x if rng.random() < true[x] / (true[x] + true[y]) else y
            matches.append((x, y, w))
        r = BradleyTerry().rate(true, matches)
        self.assertEqual(sorted(r, key=r.get, reverse=True), ["a", "b", "c", "d"])

    def test_bradley_terry_is_order_independent_and_finite(self):
        m = [("a", "b", "a"), ("b", "c", "b"), ("a", "c", "a")]
        r1 = BradleyTerry().rate("abcd", m)
        r2 = BradleyTerry().rate("abcd", list(reversed(m)))
        for k in "abcd":
            self.assertAlmostEqual(r1[k], r2[k], places=6)
        self.assertGreater(r1["a"], r1["b"])
        self.assertGreater(r1["b"], r1["c"])
        self.assertAlmostEqual(r1["d"], 1500, delta=1)  # unplayed album stays near baseline

    def test_elo_zero_sum(self):
        r = Elo().rate("ab", [("a", "b", "a")])
        self.assertAlmostEqual(r["a"], 1516)
        self.assertAlmostEqual(r["b"], 1484)


class RankerTests(TmpCase):
    def setUp(self):
        super().setUp()
        plays = {(f"Artist {i}", f"Album {i}"): 50 + i for i in range(12)}
        make_listens_db(self.dir / "l.db", plays)
        self.store = MatchupStore(self.dir / "m.db")
        self.r = Ranker(self.dir / "l.db", self.store, BradleyTerry(), 50, random.Random(1))

    def test_pairs_share_a_quartile(self):
        for _ in range(100):
            p = self.r.next_pair()
            self.assertEqual(p["a"]["quartile"], p["b"]["quartile"])
            self.assertEqual(p["a"]["quartile"], p["quartile"])
            self.assertNotEqual(p["a"]["key"], p["b"]["key"])
        self.assertEqual(self.r.next_pair(quartile=3)["quartile"], 3)

    def test_vote_is_stored_with_timestamp_and_ranked(self):
        p = self.r.next_pair()
        m = self.r.vote(p["a"]["key"], p["b"]["key"], p["b"]["key"])
        self.assertRegex(m["decided_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(m["winner"], p["b"]["key"])
        s = self.r.state()
        self.assertEqual(s["total_matchups"], 1)
        self.assertEqual(s["albums"][0]["key"], p["b"]["key"])
        self.assertEqual(self.r.undo()["id"], m["id"])
        self.assertEqual(self.r.state()["total_matchups"], 0)

    def test_rejects_cross_quartile_and_bad_winner(self):
        albums = sorted(self.r.albums().values(), key=lambda a: a.quartile)
        top, bottom = albums[0], albums[-1]
        with self.assertRaises(ValueError):
            self.r.vote(top.key, bottom.key, top.key)
        p = self.r.next_pair()
        with self.assertRaises(ValueError):
            self.r.vote(p["a"]["key"], p["b"]["key"], "someone else")


if __name__ == "__main__":
    unittest.main()
