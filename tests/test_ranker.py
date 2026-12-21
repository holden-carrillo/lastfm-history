"""Tests for the album ranker: pool, deciles, models, storage, pairing."""

import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import listenbrainz_export as lb  # noqa: E402
import urllib.error  # noqa: E402

from ranker.albums import album_key, buckets, load_albums  # noqa: E402
from ranker.metadata import YearCache, YearFetcher, fetch_release_date  # noqa: E402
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
    def test_threshold_and_case_merge(self):
        plays = {(f"Artist {i}", f"Album {i}"): 50 + i * 10 for i in range(8)}
        plays[("Short", "Too Few")] = 49
        plays[("No Album", "")] = 500
        db = self.dir / "l.db"
        make_listens_db(db, plays)
        albums = load_albums(db, 50)
        self.assertEqual(len(albums), 8)  # 49-play and blank-album excluded
        self.assertEqual(albums[0].artist, "Artist 7")  # most common spelling kept
        self.assertEqual(albums[0].plays, 120)  # upper-case variants merged

    def test_buckets_are_equal_sized(self):
        self.assertEqual(buckets(list(range(8)), 4), [1, 1, 2, 2, 3, 3, 4, 4])
        b = buckets(list(range(405)), 10)
        self.assertEqual(sorted(set(b)), list(range(1, 11)))
        self.assertTrue(all(40 <= b.count(d) <= 41 for d in range(1, 11)))
        # small pools get fewer buckets, each with at least two albums
        small = buckets(list(range(7)), 10)
        self.assertTrue(all(small.count(d) >= 2 for d in set(small)))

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
        self.years = YearCache(self.dir / "meta.db")
        self.r = Ranker(self.dir / "l.db", self.store, BradleyTerry(), 50, self.years,
                        random.Random(1))

    def _deciles(self):
        _, _, _, _, decile_of = self.r._snapshot(None, None)
        return decile_of

    def test_pairs_share_a_rating_decile(self):
        self.r.rng = random.Random(2)
        for _ in range(100):
            p = self.r.next_pair()
            d = self._deciles()
            self.assertEqual(d[p["a"]["key"]], d[p["b"]["key"]])
            self.assertNotEqual(p["a"]["key"], p["b"]["key"])
            self.assertNotIn("quartile", p)

    def test_deciles_follow_rating_not_plays(self):
        # Before any picks, ratings tie and listen count breaks the tie.
        s = self.r.state()
        self.assertEqual(s["albums"][0]["album"], "Album 11")
        low = next(a for a in s["albums"] if a["album"] == "Album 0")
        self.assertEqual(self._deciles()[low["key"]], max(self._deciles().values()))
        others = [a for a in s["albums"] if a["key"] != low["key"]]
        for o in others * 2:
            self.store.record(low, o, low["key"], None)
        s = self.r.state()
        self.assertEqual(s["albums"][0]["key"], low["key"])
        self.assertEqual(self._deciles()[low["key"]], 1)

    def test_vote_is_stored_with_timestamp_and_ranked(self):
        p = self.r.next_pair()
        drawn_decile = self._deciles()[p["a"]["key"]]
        m = self.r.vote(p["pair_id"], p["b"]["key"])
        self.assertRegex(m["decided_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(m["winner"], p["b"]["key"])
        self.assertEqual(m["decile"], drawn_decile)
        s = self.r.state()
        self.assertEqual(s["total_matchups"], 1)
        self.assertEqual(s["albums"][0]["key"], p["b"]["key"])
        self.assertEqual(self.r.undo()["id"], m["id"])
        self.assertEqual(self.r.state()["total_matchups"], 0)

    def test_rejects_unknown_pair_bad_winner_and_reuse(self):
        with self.assertRaises(ValueError):
            self.r.vote("nope", "x")
        p = self.r.next_pair()
        with self.assertRaises(ValueError):
            self.r.vote(p["pair_id"], "someone else")
        self.r.vote(p["pair_id"], p["a"]["key"])  # still valid after a bad winner
        with self.assertRaises(ValueError):
            self.r.vote(p["pair_id"], p["a"]["key"])  # but only once

    def test_remove_album_drops_its_matchups_and_restore_brings_them_back(self):
        s = self.r.state()
        x, y, z = s["albums"][:3]
        self.store.record(x, y, x["key"], None)
        self.store.record(y, z, y["key"], None)
        self.store.record(x, z, z["key"], None)
        before = self.r.state()
        r = self.r.remove_album(x["key"])
        self.assertEqual(r["matchups_dropped"], 2)
        after = self.r.state()
        self.assertEqual(after["total_matchups"], 1)
        self.assertNotIn(x["key"], [a["key"] for a in after["albums"]])
        self.assertEqual(after["pool_size"], before["pool_size"] - 1)
        self.assertEqual([m["key"] for m in after["removed"]], [x["key"]])
        # ratings recomputed from the remaining matchup only: y beat z
        ry = next(a for a in after["albums"] if a["key"] == y["key"])
        self.assertEqual((ry["wins"], ry["losses"]), (1, 0))
        for _ in range(50):
            p = self.r.next_pair()
            self.assertNotIn(x["key"], (p["a"]["key"], p["b"]["key"]))
        self.assertTrue(self.r.restore_album(x["key"]))
        self.assertEqual(self.r.state()["total_matchups"], 3)

    def test_vote_on_removed_album_is_rejected(self):
        p = self.r.next_pair()
        self.r.remove_album(p["a"]["key"])
        with self.assertRaises(ValueError):
            self.r.vote(p["pair_id"], p["b"]["key"])

    def test_score_is_ten_times_win_chance_vs_average(self):
        from ranker.server import score
        self.assertAlmostEqual(score(1500, 1500), 5.0)
        self.assertAlmostEqual(score(1900, 1500), 10 * 10 / 11)  # 10:1 odds
        self.assertAlmostEqual(score(1100, 1500), 10 / 11)
        s = self.r.state()
        self.assertTrue(all(a["score"] == 5.0 for a in s["albums"]))  # no picks yet
        x, y = s["albums"][:2]
        self.store.record(x, y, x["key"], None)
        s = self.r.state()
        top = s["albums"][0]
        self.assertEqual(top["key"], x["key"])
        self.assertGreater(top["score"], 5)
        self.assertLess(s["albums"][-1]["score"], 5.01)

    def test_year_filter(self):
        albums = list(self.r.albums().values())
        for i, a in enumerate(albums):
            a.release_mbid = f"00000000-0000-0000-0000-{i:012d}"
            self.years.put(a.release_mbid, f"{1990 + i}-01-01", "ok")
        s = self.r.state(year_from=1995, year_to=1999)
        self.assertEqual(len(s["albums"]), 5)
        self.assertTrue(all(1995 <= a["year"] <= 1999 for a in s["albums"]))
        for _ in range(30):
            p = self.r.next_pair(year_from=1995, year_to=1999)
            self.assertTrue(1995 <= p["a"]["year"] <= 1999)
            self.assertTrue(1995 <= p["b"]["year"] <= 1999)
        self.assertEqual(s["years"]["min"], 1990)

    def test_manual_year_wins_and_can_be_cleared(self):
        a = list(self.r.albums().values())[0]
        a.release_mbid = "00000000-0000-0000-0000-000000000001"
        self.years.put(a.release_mbid, "2016-01-01", "ok")
        self.assertEqual(self.r.year(a), 2016)
        self.r.set_year(a.key, 1977)
        self.assertEqual(self.r.year(a), 1977)
        self.assertEqual(YearCache(self.dir / "meta.db").manual[a.key], 1977)  # persisted
        self.r.set_year(a.key, None)
        self.assertEqual(self.r.year(a), 2016)
        with self.assertRaises(ValueError):
            self.r.set_year(a.key, 3)


class MetadataTests(TmpCase):
    def test_prefers_release_group_first_date(self):
        def fake(url):
            self.assertIn("inc=release-groups", url)
            return {"date": "2016-03-01", "release-group": {"first-release-date": "1977-02-04"}}
        self.assertEqual(fetch_release_date("x", fake), "1977-02-04")

    def test_fetcher_caches_and_skips_known(self):
        calls = []

        def fake(url):
            calls.append(url)
            if "missing" in url:
                raise urllib.error.HTTPError(url, 404, "nf", {}, None)
            return {"release-group": {"first-release-date": "2001"}}
        cache = YearCache(self.dir / "meta.db")
        f = YearFetcher(cache, fake, sleep=lambda s: None)
        f.run(["a", "missing", "a"])
        self.assertEqual(cache.years, {"a": 2001, "missing": None})
        f.run(["a", "missing"])
        self.assertEqual(len(calls), 2)  # nothing re-fetched
        self.assertEqual(YearCache(self.dir / "meta.db").years["a"], 2001)  # persisted

    def test_rate_limits_are_retried_not_skipped(self):
        attempts = {"n": 0}

        def flaky(url):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise urllib.error.HTTPError(url, 503, "slow down", {}, None)
            return {"release-group": {"first-release-date": "1999-09-09"}}
        cache = YearCache(self.dir / "meta.db")
        f = YearFetcher(cache, flaky, sleep=lambda s: None)
        f.run(["r"])
        self.assertEqual(cache.years["r"], 1999)
        self.assertEqual(f.failed, [])

    def test_persistent_failure_is_left_for_a_later_pass(self):
        def down(url):
            raise urllib.error.HTTPError(url, 503, "down", {}, None)
        cache = YearCache(self.dir / "meta.db")
        f = YearFetcher(cache, down, sleep=lambda s: None)
        f.run_until_done(["r"], passes=2, pause=0)
        self.assertFalse(cache.known("r"))
        self.assertEqual(f.failed, ["r"])
        self.assertFalse(f.running)


if __name__ == "__main__":
    unittest.main()
