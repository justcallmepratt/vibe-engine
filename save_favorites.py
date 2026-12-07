#!/usr/bin/env python3
"""Save Apple Music Favorites to Spotify Liked Songs.

Apple Music's Favorites are Spotify's Liked Songs. This finds the Favorites that are not
liked yet, matches them with the same rules as add_missing.py, and saves the matches.

Steps (each is resumable; progress lives in the local Postgres state store, see schema.sql):
  1. liked   - read Liked Songs (table liked_snapshot; --refresh to re-read)
  2. diff    - Favorites not already liked, by title + first artist -> data/favorites_missing.tsv
  3. match   - search Spotify, reusing every earlier search in match_results
               -> data/favorites_matches.tsv, data/favorites_unmatched.tsv
  4. save    - save matches to Liked Songs, a batch per request (only with --apply)

It only adds to Liked Songs: it never removes a like and never touches a playlist.
Songs already liked stay as they are, so no duplicates.

Run:  python save_favorites.py            # steps 1-3, changes nothing in Spotify
      python save_favorites.py --apply    # also step 4
"""
from __future__ import annotations

import argparse
import csv
import sys

import add_missing as am

FAVORITES_TSV = am.DATA / "apple_music_favorites.tsv"
MISSING_TSV = am.DATA / "favorites_missing.tsv"
MATCHES_TSV = am.DATA / "favorites_matches.tsv"
UNMATCHED_TSV = am.DATA / "favorites_unmatched.tsv"

# Conservative: PUT /me/tracks takes 50 ids; the 2026 PUT /me/library limit is kept under that.
SAVE_BATCH = 40


def read_favorites(path=FAVORITES_TSV) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [r for r in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE, escapechar="\\")
                if (r.get("title") or "").strip()]


def liked(sp, store, refresh: bool) -> dict[str, str]:
    """Liked Songs as {spotify_uri: song_key}."""
    cached = store.liked_tracks()
    if cached and not refresh:
        print(f"[liked] using cached Liked Songs ({len(cached):,}); --refresh to re-read")
        return cached
    tracks: dict[str, str] = {}
    print("[liked] reading Liked Songs…")
    for i, item in enumerate(am._paged(sp, sp.current_user_saved_tracks(limit=50)), 1):
        am._progress()
        tr = item.get("track")
        if tr and tr.get("uri") and tr.get("name") and tr.get("artists"):
            tracks[tr["uri"]] = am.key(tr["name"], tr["artists"][0]["name"])
        if i % 2000 == 0:
            print(f"  {i:,} liked")
    store.save_liked(tracks)
    print(f"[liked] {len(tracks):,} songs in Liked Songs")
    return tracks


def diff(favorites: list[dict], liked_keys: set[str]) -> list[dict]:
    seen, todo = set(), []
    for r in favorites:
        k = am.key(r["title"], r["artist"] or "")
        if k in liked_keys or k in seen:
            continue
        seen.add(k)
        todo.append(r)
    _write(MISSING_TSV, ["title", "artist", "album"], ([r["title"], r["artist"], r.get("album", "")] for r in todo))
    print(f"[diff] {len(favorites):,} Favorites, {len(todo):,} not in Liked Songs -> {MISSING_TSV.name}")
    return todo


def match(sp, store, todo: list[dict], liked_uris: set[str]) -> list[str]:
    state = am.search_all(sp, store, todo, label="match")
    uris, matched, unmatched = [], [], []
    for r in todo:
        v = state.get(am.key(r["title"], r["artist"] or "")) or {}
        if v.get("uri"):
            matched.append([r["title"], r["artist"], v["name"], v["artist"], v["uri"]])
            if v["uri"] not in liked_uris:  # liked under another title spelling: nothing to do
                uris.append(v["uri"])
        else:
            unmatched.append([r["title"], r["artist"], r.get("album", ""), v.get("reason", "not found")])
    _write(MATCHES_TSV, ["apple_title", "apple_artist", "spotify_title", "spotify_artist", "uri"], matched)
    _write(UNMATCHED_TSV, ["title", "artist", "album", "reason"], unmatched)
    uris = list(dict.fromkeys(uris))
    print(f"[match] {len(uris):,} to save, {len(unmatched):,} unmatched -> {UNMATCHED_TSV.name}")
    return uris


def _write(path, header, rows) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(header)
        w.writerows(rows)


def save_to_library(sp, uris: list[str]) -> None:
    """PUT /me/library (Spotify's 2026 endpoint); falls back to PUT /me/tracks where that is missing."""
    import spotipy

    if not getattr(sp, "_legacy_save", False):
        try:
            sp._put("me/library", uris=",".join(uris))
            return
        except spotipy.SpotifyException as e:
            if e.http_status not in (404, 405):
                raise
            print("  PUT /me/library not available; using PUT /me/tracks")
            sp._legacy_save = True
    sp.current_user_saved_tracks_add([u.rsplit(":", 1)[-1] for u in uris])


def save(sp, store, uris: list[str], saver=save_to_library) -> None:
    done = set(store.saved_favorites())
    todo = [u for u in uris if u not in done]
    print(f"[save] {len(done):,} already saved, {len(todo):,} to save")
    for i in range(0, len(todo), SAVE_BATCH):
        batch = todo[i:i + SAVE_BATCH]
        saver(sp, batch)
        store.add_saved_favorites(batch)  # recorded right after Spotify accepts them
        am._progress()
        n = i + len(batch)
        if n % 1000 < len(batch) or n == len(todo):
            print(f"  {n:,}/{len(todo):,} saved")
    print(f"[save] done: {len(store.saved_favorites()):,} Favorites saved to Liked Songs in total")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="save matched Favorites to Liked Songs")
    ap.add_argument("--refresh", action="store_true", help="re-read Liked Songs")
    args = ap.parse_args()

    if not FAVORITES_TSV.exists():
        sys.exit(f"Export your Apple Music Favorites to {FAVORITES_TSV} first (see the README).")

    from store import PgStore

    store = PgStore()
    if not store.try_lock():
        sys.exit("Another Vibe Engine run is already going. Let it finish, or stop it, before starting "
                 "another: two runs at once double the requests and can get the app blocked by Spotify.")

    run_id = store.start_run("favorites-apply" if args.apply else "favorites-dry-run")
    stats: dict = {}
    try:
        am._start_heartbeat()
        sp = am.client()
        tracks = liked(sp, store, args.refresh)
        favorites = read_favorites()
        todo = diff(favorites, set(tracks.values()))
        uris = match(sp, store, todo, set(tracks))
        stats = {"favorites": len(favorites), "liked": len(tracks), "not_liked": len(todo), "to_save": len(uris)}
        if args.apply:
            save(sp, store, uris)
            stats["saved_total"] = len(store.saved_favorites())
        else:
            print(f"\nDry run: nothing changed in Spotify. Check {MATCHES_TSV.name}, then rerun with --apply.")
    except am.RateLimitTooLong as e:
        from datetime import datetime, timedelta

        retry_at = datetime.now() + timedelta(seconds=e.seconds)
        store.finish_run(run_id, "failed", {**stats, "error": "rate_limited", "retry_at": retry_at.isoformat()})
        sys.exit(f"\nSpotify has paused this app for about {e.seconds / 3600:.1f} hours. Progress is saved. "
                 f"Run the same command again after {retry_at:%a %b %d, %I:%M %p}.")
    except BaseException as e:
        store.finish_run(run_id, "failed", {**stats, "error": type(e).__name__})
        raise
    store.finish_run(run_id, "done", stats)


if __name__ == "__main__":
    main()
