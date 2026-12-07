# Vibe Engine

Spotify playlists built with Claude agents and music-psychology research.

Vibe Engine takes a music library spread across Apple Music and Spotify and makes it usable in Spotify:

- one complete library, with no songs missing and no duplicate playlists
- 12 "vibe" playlists of 100+ songs each, sorted by headspace
- party playlists ordered on an energy arc, not just shuffled by tempo

Spotify's own tools (Smart Reorder, Mix, Prompted Playlist) sort by tempo and key, or by a prompt. None of them plans a mood or energy arc across a whole set, and libraries imported from other services end up full of duplicates. Vibe Engine fills those gaps.

> **Status:** in progress. Two tools are built and tested: **`add_missing.py`** and **`save_favorites.py`**. Playlist building, reordering and the weekly chart agent come next (see [Roadmap](#roadmap)).

---

## Contents

- [How it works](#how-it-works)
- [The 12 vibes](#the-12-vibes)
- [Tool 1: add missing Apple Music songs](#tool-1-add-missing-apple-music-songs)
- [Tool 2: Favorites to Liked Songs](#tool-2-favorites-to-liked-songs)
- [Matching rules](#matching-rules)
- [Design decisions](#design-decisions)
- [Project layout](#project-layout)
- [Testing](#testing)
- [Roadmap](#roadmap)
- [Research](#research)
- [Licence](#licence)

---

## How it works

| Layer | What it does |
| --- | --- |
| Data | Spotify Web API (your own playlists), the Apple Music library (read from the Music app), weekly charts from kworb.net, BPM and energy from Chosic |
| Agents | Claude agents check for duplicates, research songs and sort them into vibes; a lead agent plans each run |
| Automation | Python scripts built on [spotipy](https://github.com/spotipy-dev/spotipy) find missing songs, fill playlists, reorder and dedupe them; a weekly charts task suggests new songs |
| Rules | Research-backed rules for each vibe, and a party energy arc for the Group playlists |
| Output | 12 playlists in Personal and Group folders, played with Spotify Mix |

Jobs **propose** changes and you **approve** them. Every write to Spotify happens only after a dry run you have reviewed.

## The 12 vibes

**Personal: 8 playlists, all your own songs**

| Vibe | Headspace |
| --- | --- |
| Villain arc | rage, dark, aggressive energy |
| From the heart | romantic and melodic, in Hindi and English |
| Inquilab | desi rap and hip-hop |
| Open road | driving |
| Lock in | focus and deep work |
| Iron | gym |
| 2 AM | late at night, reflective |
| Heartbreak hotel | sad songs and longing |

**Group: 4 playlists, 70% your songs and 30% new**

| Vibe | Headspace |
| --- | --- |
| Pregame | high-energy party |
| Festival lights | Diwali, Bollywood party, celebration |
| Golden era | old-school classics everyone knows |
| White girl party | sing-along pop anthems |

Group playlists are each one ordered party set. Energy never drops below about 5 out of 10, the biggest anthems come at songs 81–90, and sing-alongs close the night.

---

## Tool 1: add missing Apple Music songs

`add_missing.py` finds the songs in an Apple Music library that are not in Spotify yet, in Liked Songs or in any playlist you own. It then adds them to private playlists named **Apple Music – missing (1)**, **(2)** and so on.

It **never** deletes anything and **never** changes Liked Songs.

### What it does

1. **Snapshot:** reads Liked Songs and every playlist you own (cached in `data/spotify_library.json`).
2. **Diff:** compares the Apple Music list against that snapshot and writes `data/missing.tsv`.
3. **Match:** searches Spotify for each missing song using the [matching rules](#matching-rules), then writes:
   - `data/matches.tsv`: each Apple song next to the Spotify track it matched
   - `data/unmatched.tsv`: the songs it couldn't match, each with a reason, for you to review
4. **Apply** (only with `--apply`): adds the matches, 100 per request, to playlists of at most 9,900 songs each, which keeps them under Spotify's 10,000-track cap.

Every step saves its progress to the local Postgres state store, so you can stop the script with Ctrl-C and run it again to continue where it left off. Each run is logged in the `runs` table.

### Requirements

- macOS with the Music app (to export your library)
- Python 3.11 or newer
- PostgreSQL 18 running locally (Homebrew), for the state store
- a Spotify account, plus an app in the [Spotify developer dashboard](https://developer.spotify.com/dashboard)

### Setup

1. **Create a Spotify app.** In the developer dashboard, click **Create app**, set the redirect URI to `http://127.0.0.1:8888/callback`, and tick **Web API**. Copy the Client ID. No client secret is needed, because the script signs in with PKCE.
2. **Install the dependencies:**

   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```

3. **Start the state store** (Homebrew PostgreSQL 18 on port 5433, so it can't clash with another Postgres on 5432):

   ```bash
   brew install postgresql@18
   sed -i '' -E 's/^#?port = [0-9]+/port = 5433/' /opt/homebrew/var/postgresql@18/postgresql.conf
   brew services start postgresql@18
   /opt/homebrew/opt/postgresql@18/bin/createdb -p 5433 vibe_engine
   ```

   The script creates its tables on first run from `schema.sql`. To use a different database, set `DATABASE_URL`. Back it up with `pg_dump -p 5433 -Fc vibe_engine > vibe_engine.dump`.
4. **Configure it:** copy `.env.example` to `.env` and paste in your Client ID.
5. **Export your Apple Music library** to `data/apple_music_tracks.tsv`. This is a tab-separated file with the columns `title`, `artist`, `album` and `duration_s`. The bulk AppleScript export is in [Exporting the Apple Music library](#exporting-the-apple-music-library).

### Run

Start with a dry run. It reads, compares and searches, but changes nothing in Spotify:

```bash
.venv/bin/python add_missing.py
```

The first run opens a browser so you can sign in to Spotify. Then look over `data/matches.tsv` and `data/unmatched.tsv`. When the matches look right, add them:

```bash
.venv/bin/python add_missing.py --apply
```

Add `--refresh` to read your Spotify library again instead of using the cached snapshot. Progress files from versions before the state store existed (`data/*.json`) load once with `--import-json`.

### Exporting the Apple Music library

Reading tracks one at a time over AppleScript takes hours for a large library, so the export asks the Music app for each field in a single call. It joins the values with ASCII record-separator characters so that titles containing line breaks can't misalign the columns.

```applescript
tell application "Music"
  set lp to library playlist 1
  set ns to name of every track of lp
  set ars to artist of every track of lp
  set als to album of every track of lp
  set ds to duration of every track of lp
end tell
```

On the author's library this read 62,042 tracks in a few seconds, which came down to 54,854 unique songs once duplicates by title and artist were removed.

## Tool 2: Favorites to Liked Songs

Apple Music's **Favorites** are Spotify's **Liked Songs**. `save_favorites.py` saves the Favorites that aren't liked yet, using the same [matching rules](#matching-rules) as tool 1.

It only **adds** to Liked Songs. It never removes a like and never touches a playlist. A song that is already liked stays as it is, so nothing is duplicated.

### What it does

1. **Liked:** reads Liked Songs once and caches it in the state store (`--refresh` reads it again).
2. **Diff:** finds the Favorites that aren't liked, by title and first artist, and writes `data/favorites_missing.tsv`.
3. **Match:** searches Spotify for each one, and writes `data/favorites_matches.tsv` and `data/favorites_unmatched.tsv`. Searches are shared with tool 1 through `match_results`, so a song tool 1 already searched costs no request. A match that turns out to be liked already is skipped.
4. **Save** (only with `--apply`): saves the matches to Liked Songs, 40 per request. Each batch is recorded as soon as Spotify accepts it, so a stopped run continues where it left off. It uses Spotify's 2026 endpoint, `PUT /me/library`, and falls back to the older `PUT /me/tracks` only if the new one isn't there.

It shares the run lock with tool 1, so the two can never run at the same time.

### Export your Favorites

Export them to `data/apple_music_favorites.tsv`, with the same columns as the full library export (`title`, `artist`, `album`, `duration_s`). Ask the Music app for only the favorited tracks:

```applescript
tell application "Music"
  set lp to library playlist 1
  set ns to name of (every track of lp whose favorited is true)
  set ars to artist of (every track of lp whose favorited is true)
  set als to album of (every track of lp whose favorited is true)
  set ds to duration of (every track of lp whose favorited is true)
end tell
```

On macOS versions before Sonoma the property is called `loved` instead of `favorited`.

### Run

Once you've signed in again (the first run asks for the `user-library-modify` permission), start with a dry run:

```bash
.venv/bin/python save_favorites.py
```

Check `data/favorites_matches.tsv` and `data/favorites_unmatched.tsv`, then save:

```bash
.venv/bin/python save_favorites.py --apply
```

---

## Matching rules

These rules come from the project's research (see [Research](#research)).

| Rule | Why |
| --- | --- |
| **Identity = title + first artist + duration (within 10 s)** | The Music app doesn't expose ISRC codes, so duration stands in for them to tell different recordings apart. |
| **Remove noise before comparing** | "(feat. …)", "- Remastered 2019", "(Explicit)" and accents are stripped, and only the first credited artist is used, because Apple and Spotify list collaborators differently. |
| **Original versions only** | Live, remix, karaoke, cover, acoustic, sped-up, slowed and similar versions are rejected, unless the Apple title is itself that version. |
| **Explicit over clean** | When both versions exist, the explicit one wins. |
| **No guessing** | Anything it can't place goes to `unmatched.tsv` with one of these reasons: `not found`, `only live/remix/cover versions found` or `duration off by Ns`. |

Among the candidates that pass, it ranks an exact title first, then explicit over clean, then the closest duration.

## Design decisions

- **Dry run first:** writing to Spotify always takes a separate `--apply`, after you've reviewed the output. Jobs propose and you approve.
- **One writer per playlist:** the script writes only to the playlists it creates, never to playlists you curate by hand.
- **Local state store:** a PostgreSQL 18 database on your Mac records the library snapshot, every match with its reason, the playlists the tool owns, every track it added (in order) and a log of runs. Spotify is a projection of that state. It runs locally rather than in the cloud so your listening data stays on your machine, and because it is plain Postgres the schema can move to a hosted database unchanged.
- **Resumable:** matches are saved every 100 songs, and each batch of added tracks is recorded as soon as Spotify accepts it, so a stopped run continues from the last save.
- **Rate limits:** the script waits out short Spotify 429 pauses, and a heartbeat line in the log shows when it's paused, so a pause doesn't look like a crash. If Spotify asks for a wait longer than 10 minutes (it can block an app for about 24 hours), the run saves its progress, logs itself as rate-limited in `runs`, and exits with the time to try again, instead of hanging.
- **One run at a time:** each run takes a Postgres advisory lock. A second copy started while one is going stops immediately, because two runs double the requests and can get the app blocked. The lock is released when the run ends, even if it crashes.
- **Private by default:** your library, the match results and the Spotify token stay on your Mac: in the local database, or in `data/`, which git ignores.

## Project layout

```text
add_missing.py           # tool 1: find and add missing Apple Music songs
save_favorites.py        # tool 2: save Apple Music Favorites to Liked Songs
store.py                 # state store: PgStore (PostgreSQL) and MemoryStore (tests)
schema.sql               # tables: library_snapshot, match_results, managed_playlists, added_tracks, runs,
                         #         liked_snapshot, liked_saves
tests/                   # tests with a fake Spotify client
requirements.txt
.env.example             # SPOTIPY_CLIENT_ID, SPOTIPY_REDIRECT_URI, DATABASE_URL
data/                    # your library, results and token (git-ignored)
```

## Testing

The tests use a fake Spotify client and never touch the network. They run against an in-memory store, and also against real PostgreSQL when `TEST_DATABASE_URL` is set:

```bash
python3 tests/test_add_missing.py && python3 tests/test_save_favorites.py
export TEST_DATABASE_URL=postgresql://localhost:5433/vibe_engine_test
python3 tests/test_add_missing.py && python3 tests/test_save_favorites.py
```

They cover:

- title and artist normalisation
- telling different songs apart (Martin Garrix's "Animals" is not Maroon 5's)
- rejecting live, remix and karaoke versions
- explicit over clean
- the duration tolerance
- splitting songs across playlists at the size cap, and resuming after a stop
- Favorites: already-liked songs skipped (including through "(feat. …)"), earlier searches reused, saving in batches and resuming after a stop, and the fallback between Spotify's two save endpoints
- the Postgres store: snapshots replace rather than append, re-searches overwrite, the run log, and importing older JSON progress

CI runs them on every push, with a PostgreSQL 18 service.

## Roadmap

- [x] Find and add missing Apple Music songs (`add_missing.py`)
- [x] Save Apple Music Favorites to Liked Songs (`save_favorites.py`)
- [ ] Merge the remaining duplicate playlists (merge first, then delete, after checking each one)
- [x] Local state store (PostgreSQL 18): library snapshot, matches, owned playlists, added tracks, run log
- [ ] Extend the state store with what each vibe playlist should contain and a suggestions queue (proposed → approved → applied)
- [ ] Fill and order the 12 vibe playlists, with the energy arc for Group playlists
- [ ] A taste profile from Spotify's Extended Streaming History
- [ ] A reconciler that compares what each playlist should hold with what Spotify has, using `snapshot_id` so concurrent edits are never overwritten
- [ ] Weekly charts and monthly party-refresh agents writing suggestions to the queue

## Research

The vibe and party rules draw on the following:

- **Playlist co-occurrence:** this underpins Spotify's [Million Playlist Dataset and the RecSys Challenge 2018](https://arxiv.org/abs/1810.01520). Group playlists use it to rank songs across public playlists with 200+ saves.
- **Familiarity:** it's [the strongest predictor of liking music](https://www.frontiersin.org/journals/neuroscience/articles/10.3389/fnins.2017.00147/full), which is why crowd favourites anchor the party sets.
- **Over-exposure:** liking rises over the first few plays, then falls with too many ([an inverted U](https://sites.utm.utoronto.ca/sites/sites.utm.utoronto.ca.glenn_website/files/download/SP&V2008.pdf)). So anthems rotate monthly, and each one appears in at most two Group playlists.
- **Popularity bias:** [it favours a few big hits](https://arxiv.org/abs/2208.09517), so new picks deliberately reach past the top 25.
- **Diversity:** good playlists are [similar, but not too similar](https://arxiv.org/abs/1511.07004).

## Licence

[MIT](LICENSE)
