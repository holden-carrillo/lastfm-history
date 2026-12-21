# lastfm-history

Tools for exploring my Last.fm listening history. The first one is an
exporter that pulls the full scrobble history into a local SQLite database
and a CSV file, so analysis can happen offline.

## Setup

1. **Get an API key.** While signed in to Last.fm, go to
   <https://www.last.fm/api/account/create>, enter an app name and short
   description (the callback URL can stay blank), and submit. You'll get an
   **API key** and a **shared secret**.
2. **Make your history readable.** In Last.fm *Settings → Privacy*, make sure
   *Hide recent listening information* is off, or the API returns error 17.
3. **Configure.** Needs Python 3.9 or newer; no packages to install.
   ```bash
   cp .env.example .env
   # edit .env and set LASTFM_API_KEY and LASTFM_USERNAME
   ```
   `.env` and `data/` are gitignored, so your key and listening history stay
   out of the repo.

## Export your history

```bash
python lastfm_export.py
```

This writes:

| File | What it is |
| --- | --- |
| `data/scrobbles.db` | SQLite database, table `scrobbles` |
| `data/scrobbles.csv` | Same data as CSV, oldest first |

The first run downloads everything, 200 scrobbles per request at about four
requests a second, so 100,000 scrobbles takes roughly two to three minutes.
If it stops partway (Ctrl+C, network drop, API hiccup), run it again: it
resumes from the oldest scrobble already saved. After that, each run only
fetches scrobbles newer than the newest one stored.

Options:

```
--user NAME     use a different Last.fm username than LASTFM_USERNAME
--db PATH       database location (default data/scrobbles.db)
--csv PATH      CSV location (default data/scrobbles.csv)
--no-csv        update the database only
--csv-only      rewrite the CSV from the database without calling the API
```

### Columns

`uts` (Unix time), `played_at` (UTC, ISO 8601), `artist`, `album`, `track`,
`artist_mbid`, `album_mbid`, `track_mbid` (MusicBrainz IDs, often blank),
`url`.

Rows are deduplicated on (time, artist, album, track), so two identical
scrobbles in the same second count once. The currently playing track is
skipped until Last.fm records it as a scrobble.

### Quick queries

```bash
sqlite3 data/scrobbles.db "
  SELECT artist, COUNT(*) AS plays FROM scrobbles
  GROUP BY artist ORDER BY plays DESC LIMIT 20;"

sqlite3 data/scrobbles.db "
  SELECT substr(played_at, 1, 4) AS year, COUNT(*) FROM scrobbles
  GROUP BY year ORDER BY year;"
```

Or in pandas: `pd.read_csv("data/scrobbles.csv", parse_dates=["played_at"])`.

## Tests

```bash
python -m unittest discover tests
```

The tests use a fake API client, so they need no key or network.
