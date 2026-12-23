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
- **Quartiles:** the pool is sorted by listen count and cut into four
  equal-sized groups (Q1 = most played). Both albums in a matchup always come
  from the same quartile. You can draw from all quartiles or lock to one.
- **Pairing:** random within the quartile, nudged toward albums with fewer
  matchups so everything gets rated, and avoiding pairs you judged recently.
- **Storage:** each pick is a row in `data/matchups.db` (table `matchups`)
  with a UTC timestamp, both albums, the winner and the quartile. It is a
  separate file from the exporter's database, and `data/` is gitignored.
  *Export CSV* in the page downloads every matchup.
- **Ratings:** Bradley-Terry, fitted to all matchups at once, so the order of
  your picks doesn't matter. Shown on the Elo scale (1500 = average, +400 =
  10:1 odds). Ratings are recomputed from the full history on every request,
  so swapping the model re-rates everything. Add your own class to
  `ranker/models.py` (one `rate(album_ids, matches)` method) and register it in
  `MODELS`; `--model elo` is there as an example.

Keys: <kbd>←</kbd>/<kbd>→</kbd> pick, <kbd>Space</kbd> skip,
<kbd>Z</kbd> undo the last pick.

Options: `--min-plays N`, `--model bt|elo`, `--port N`, `--listens PATH`,
`--matchups PATH`, `--no-browser`.

Album covers come from the Cover Art Archive when ListenBrainz matched the
release to MusicBrainz; otherwise the card shows a coloured tile.

## Weekly charts

A local web page with your own weekly charts, in the ranker's style.

```bash
python3 -m charts        # opens http://127.0.0.1:8766
```

- **Weekly:** top 25 songs, 15 artists and 20 albums for every week. Click a
  row for its full chart run; <kbd>←</kbd>/<kbd>→</kbd> change the week.
- **Score:** plays over twelve weeks, weighted 1, 0.5, 0.42, 0.35, 0.3, 0.25,
  0.2, 0.17, 0.14, 0.12, 0.1, 0.08 from newest to oldest (`WEIGHTS` in
  `charts/engine.py`). The drop after the first week lets new releases fall
  back instead of climbing; the long tail keeps the chart steady. Weeks
  run from Thursday 9 PM to the next Thursday 8:59 PM Pacific, when new albums
  come out, and are dated by the Thursday they end on. Only finished weeks are charted,
  and the first chart needs six weeks of history before it.
- **Artist pages:** click any artist's name for their run on the artist chart,
  their albums by placement and by score, and every song that charted, highest
  peak first, each with its own chart.
- **Movement:** ▲/▼ places since last week, NEW for a first appearance, RE for
  a return.
- **Other views:** every run at #1; album, song and artist of the month;
  artist rankings by quarter (that quarter plus the one before), year and all
  time; most played songs by release year; and all-time records.
- **Release years** come from the ranker's cache (`data/album_meta.db`), so
  that view covers the albums the ranker has looked up.
- Different spellings of an artist or title count together (accents, case,
  punctuation, "Travi$"), and "(feat. …)" is ignored when matching songs.

It reads `data/listens.db` and never changes it. Re-run the exporter, then
reload the page. `--html FILE` writes the whole thing to one file that opens
without the server. Other options: `--port N`, `--listens PATH`, `--meta PATH`,
`--no-browser`.

## Tests

```bash
python3 -m unittest discover tests
```

The tests use a fake API client, so they need no account or network.
