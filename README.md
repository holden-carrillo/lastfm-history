# lastfm-history

Tools for exploring my listening history. The first one is an exporter that
pulls my full ListenBrainz history into a local SQLite database and a CSV
file, so analysis can happen offline.

> Why ListenBrainz? Since 1 December 2026, reading data through the Last.fm
> API needs a Last.fm Pro subscription. ListenBrainz is free and open, and
> can import an existing Last.fm history.

## Setup

1. **Create a ListenBrainz account** at <https://listenbrainz.org/login/>
   (it signs in with a free MusicBrainz account).
2. **Bring in your history.** In ListenBrainz, go to *Settings → Import
   listens* and import from Last.fm (or upload a Last.fm/Spotify export
   there). Then connect your music service (*Settings → Connect services*) or
   point your scrobbler at ListenBrainz so new plays keep arriving.
3. **Configure.** Needs Python 3.9 or newer; no packages to install.
   ```bash
   cp .env.example .env
   # edit .env and set LISTENBRAINZ_USERNAME
   ```
   A user token (from <https://listenbrainz.org/settings/>) is optional; it
   only raises the rate limit. `.env` and `data/` are gitignored, so your
   token and listening history stay out of the repo.

## Export your history

```bash
python3 listenbrainz_export.py
```

This writes:

| File | What it is |
| --- | --- |
| `data/listens.db` | SQLite database, table `listens` |
| `data/listens.csv` | Same data as CSV, oldest first |

The first run downloads everything, 1,000 listens per request. If it stops
partway (Ctrl+C, network drop, rate limit), run it again: it resumes from the
oldest listen already saved. After that, each run only fetches listens newer
than the newest one stored.

Options:

```
--user NAME     use a different username than LISTENBRAINZ_USERNAME
--db PATH       database location (default data/listens.db)
--csv PATH      CSV location (default data/listens.csv)
--no-csv        update the database only
--csv-only      rewrite the CSV from the database without calling the API
```

### Columns

| Column | Meaning |
| --- | --- |
| `uts` | Unix time of the listen |
| `played_at` | Same, as UTC ISO 8601 |
| `artist`, `album`, `track` | As submitted |
| `duration_ms` | Track length, when known |
| `recording_mbid`, `release_mbid`, `artist_mbids` | MusicBrainz IDs from ListenBrainz's matching (artist IDs joined with `;`); blank when unmatched |
| `recording_msid` | ListenBrainz's own ID for the submitted listen |
| `source` | Music service or scrobbler that sent it, when known |

Rows are deduplicated on (time, artist, album, track), so two identical
listens in the same second count once.

### Quick queries

```bash
sqlite3 data/listens.db "
  SELECT artist, COUNT(*) AS plays FROM listens
  GROUP BY artist ORDER BY plays DESC LIMIT 20;"

sqlite3 data/listens.db "
  SELECT substr(played_at, 1, 4) AS year, COUNT(*) FROM listens
  GROUP BY year ORDER BY year;"
```

Or in pandas: `pd.read_csv("data/listens.csv", parse_dates=["played_at"])`.

## Rank albums head-to-head

A local web page that shows you two albums at a time; you pick the one you
like more, and every pick feeds a ranking.

```bash
python3 -m ranker        # opens http://127.0.0.1:8765
```

- **Pool:** every album with at least 50 listens in `data/listens.db`
  (artist + album, compared case-insensitively; listens without an album name
  are skipped). The pool refreshes automatically after you re-run the exporter.
- **Deciles:** the pool is sorted by current rating and cut into ten
  equal-sized groups, and both albums in a matchup always come from the same
  one, so you don't waste picks on obvious mismatches. Deciles are recomputed
  on every draw (and within any year filter). Before any picks every album
  ties, so listen count breaks the tie. Deciles aren't shown in the page.
- **Release years:** on start the server looks up each album's original
  release year on MusicBrainz (about one per second; cached in
  `data/album_meta.db`, so only new albums are looked up later). Filter by
  decade or a year range; deciles are then recomputed within that range.
  `python3 -m ranker.metadata` fills the cache without starting the page.
  Rate-limited lookups are retried, and anything still missing is retried
  on the next start. For albums MusicBrainz can't date, click the year (or
  *add year*) under an album in Rankings and type one; *No year* lists them.
  Manual years are kept in `album_meta.db` and override MusicBrainz.
- **Pairing:** random within the decile, nudged toward albums with fewer
  matchups so everything gets rated, and avoiding pairs you judged recently.
- **Storage:** each pick is a row in `data/matchups.db` (table `matchups`)
  with a UTC timestamp, both albums, the winner and their shared decile. It is a
  separate file from the exporter's database, and `data/` is gitignored.
  *Export CSV* in the page downloads every matchup.
- **Ratings:** Bradley-Terry, fitted to all matchups at once, so the order of
  your picks doesn't matter. Displayed as a 0–10 score: 10 × the chance of
  beating an average album in your pool (5.00 = average). The underlying
  Bradley-Terry rating is in the tooltip on each rankings row. Ratings are recomputed from the full history on every request,
  so swapping the model re-rates everything. Add your own class to
  `ranker/models.py` (one `rate(album_ids, matches)` method) and register it in
  `MODELS`; `--model elo` is there as an example.

- **Removing albums:** *Remove this album* under a card, or the × on a
  rankings row, takes an album out of the pool (for deluxe editions, singles
  and the like). Every matchup it was in stops counting and ratings are
  recomputed. The rows stay in `matchups.db`, so *Restore* under *Removed
  albums* brings the album and its matchups back.

Keys: <kbd>←</kbd>/<kbd>→</kbd> pick, <kbd>Space</kbd> skip,
<kbd>Z</kbd> undo the last pick.

Options: `--min-plays N`, `--model bt|elo`, `--port N`, `--listens PATH`,
`--matchups PATH`, `--meta PATH`, `--no-fetch` (skip MusicBrainz lookups),
`--no-browser`.

Album covers come from the Cover Art Archive when ListenBrainz matched the
release to MusicBrainz; otherwise the card shows a coloured tile.

## Tests

```bash
python3 -m unittest discover tests
```

The tests use a fake API client, so they need no account or network.
