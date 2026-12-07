#!/usr/bin/env python3
"""Add Apple Music songs that are missing from Spotify to private playlists.

Steps (each is resumable; progress lives in the local Postgres state store, see schema.sql):
  1. snapshot  - read Liked Songs + every playlist you own (table library_snapshot)
  2. diff      - compare data/apple_music_tracks.tsv against it -> data/missing.tsv
  3. match     - search Spotify for each missing song -> data/matches.tsv, data/unmatched.tsv
  4. apply     - add matches to "Apple Music – missing (N)" playlists (only with --apply)

Run:  python add_missing.py            # steps 1-3, changes nothing in Spotify
      python add_missing.py --apply    # also step 4
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

DATA = Path(__file__).parent / "data"
APPLE_TSV = DATA / "apple_music_tracks.tsv"
MISSING_TSV = DATA / "missing.tsv"
MATCHES_TSV = DATA / "matches.tsv"
UNMATCHED_TSV = DATA / "unmatched.tsv"

PLAYLIST_PREFIX = "Apple Music – missing"
PLAYLIST_CAP = 9_900  # Spotify caps playlists at 10,000 tracks
# user-library-modify is for save_favorites.py; one token serves both tools
SCOPES = "user-library-read user-library-modify playlist-read-private playlist-modify-private"

# ---------------------------------------------------------------- normalising

_FEAT = re.compile(r"\s*[\(\[]\s*(feat\.?|ft\.?|featuring|with)\s[^\)\]]*[\)\]]", re.I)
_SUFFIX = re.compile(
    r"\s+-\s+(.*\b(remaster(ed)?|version|edit|mono|stereo|live|deluxe|explicit|clean)\b.*)$", re.I
)
_PAREN_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(remaster(ed)?|explicit|clean|radio edit|album version|bonus track)\b[^\)\]]*[\)\]]",
    re.I,
)
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&| and | x | feat\.?| ft\.?| featuring| with)\s*", re.I)


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("’", "'")
    s = re.sub(r"[^\w\s']", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_title(title: str) -> str:
    t = _FEAT.sub("", title)
    t = _PAREN_NOISE.sub("", t)
    t = _SUFFIX.sub("", t)
    return _fold(t)


def first_artist(artist: str) -> str:
    return _ARTIST_SPLIT.split(artist.strip(), maxsplit=1)[0]


def norm_artist(artist: str) -> str:
    """First credited artist only; Apple and Spotify list collaborators differently."""
    return _fold(first_artist(artist))


def key(title: str, artist: str) -> str:
    return f"{norm_title(title)}|{norm_artist(artist)}"


# ---------------------------------------------------------------- heartbeat

_last_progress = time.monotonic()


def _progress() -> None:
    global _last_progress
    _last_progress = time.monotonic()


def _start_heartbeat(every_s: int = 60) -> None:
    """Spotify 429s make spotipy sleep silently; say so in the log instead of looking stuck."""
    import threading

    def beat():
        while True:
            time.sleep(every_s)
            idle = time.monotonic() - _last_progress
            if idle >= every_s:
                print(f"  …no progress for {idle / 60:.0f} min (likely a Spotify rate-limit pause; "
                      "it resumes on its own)", flush=True)

    threading.Thread(target=beat, daemon=True).start()


# ---------------------------------------------------------------- spotify

MAX_WAIT_S = 600  # a longer Spotify rate-limit wait ends the run instead of hanging


class RateLimitTooLong(Exception):
    """Spotify asked for a wait longer than MAX_WAIT_S (e.g. a 24-hour app block)."""

    def __init__(self, seconds: float):
        super().__init__(f"Spotify asked to wait {seconds:.0f}s")
        self.seconds = seconds


def capped_retry_class():
    from urllib3.util.retry import Retry

    class CappedRetry(Retry):
        def sleep_for_retry(self, response):
            # read the header ourselves: urllib3 caps get_retry_after() at 6 hours
            raw = (response.headers.get("Retry-After") or "").strip() if response is not None else ""
            wait = float(raw) if raw.replace(".", "", 1).isdigit() else self.get_retry_after(response)
            if wait and wait > MAX_WAIT_S:
                raise RateLimitTooLong(wait)
            return super().sleep_for_retry(response)

    return CappedRetry


def spotify_class():
    import requests
    import spotipy

    class CappedSpotify(spotipy.Spotify):
        """spotipy.Spotify whose retries refuse waits longer than MAX_WAIT_S."""

        def _build_session(self):
            self._session = requests.Session()
            retry = capped_retry_class()(
                total=self.retries, connect=None, read=False,
                allowed_methods=frozenset(["GET", "POST", "PUT", "DELETE"]),
                status=self.status_retries, backoff_factor=self.backoff_factor,
                status_forcelist=self.status_forcelist,
            )
            adapter = requests.adapters.HTTPAdapter(max_retries=retry)
            self._session.mount("http://", adapter)
            self._session.mount("https://", adapter)

    return CappedSpotify

def client():
    from spotipy.oauth2 import SpotifyPKCE

    env = Path(__file__).parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() and v.strip():
                os.environ.setdefault(k.strip(), v.strip())
    cid = os.environ.get("SPOTIPY_CLIENT_ID")
    if not cid:
        sys.exit("Set SPOTIPY_CLIENT_ID (in .env or the environment) to your Spotify app's Client ID.")
    auth = SpotifyPKCE(
        client_id=cid,
        redirect_uri=os.environ.get("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        scope=SCOPES,
        cache_path=str(DATA / ".spotify_token"),
        open_browser=True,
    )
    return spotify_class()(auth_manager=auth, retries=10, status_retries=10, backoff_factor=0.5)


def _paged(sp, page):
    while page:
        yield from page["items"]
        page = sp.next(page) if page.get("next") else None


def snapshot(sp, store, refresh: bool) -> set[str]:
    cached = store.library_keys()
    if cached and not refresh:
        print(f"[snapshot] using cached library ({len(cached):,} songs); --refresh to re-read")
        return cached

    keys: set[str] = set()

    def take(track):
        _progress()
        if track and track.get("name") and track.get("artists"):
            keys.add(key(track["name"], track["artists"][0]["name"]))

    print("[snapshot] reading Liked Songs…")
    for i, item in enumerate(_paged(sp, sp.current_user_saved_tracks(limit=50)), 1):
        take(item.get("track"))
        if i % 2000 == 0:
            print(f"  {i:,} liked")

    me = sp.current_user()["id"]
    playlists = [p for p in _paged(sp, sp.current_user_playlists(limit=50)) if p and p["owner"]["id"] == me]
    print(f"[snapshot] reading {len(playlists)} playlists you own…")
    for p in playlists:
        page = sp.playlist_items(p["id"], limit=100, additional_types=("track",),
                                 fields="items(track(name,artists(name))),next")
        for item in _paged(sp, page):
            take(item.get("track"))

    store.save_library(keys)
    print(f"[snapshot] {len(keys):,} unique songs already in Spotify")
    return keys


# ---------------------------------------------------------------- steps

def read_apple() -> list[dict]:
    with APPLE_TSV.open(encoding="utf-8") as f:
        return [r for r in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE, escapechar="\\")
                if (r.get("title") or "").strip()]


def _duration(r: dict) -> int | None:
    try:
        d = int(r.get("duration_s") or 0)
    except ValueError:
        return None
    return d or None


def diff(apple: list[dict], have: set[str]) -> list[dict]:
    seen, missing = set(), []
    for r in apple:
        k = key(r["title"], r["artist"] or "")
        if k in have or k in seen:
            continue
        seen.add(k)
        missing.append(r)
    with MISSING_TSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["title", "artist", "album"])
        w.writerows([r["title"], r["artist"], r["album"]] for r in missing)
    print(f"[diff] {len(apple):,} Apple Music songs, {len(missing):,} not in Spotify -> {MISSING_TSV.name}")
    return missing


# Research rules (Vibe Engine build plan): original versions only, explicit over clean,
# track identity = normalised title + artist + duration, unmatched songs go to a human queue.
DURATION_TOLERANCE_S = 10
_VARIANT = re.compile(
    r"\b(live|remix|rmx|karaoke|instrumental|acoustic|cover|sped up|slowed|reverb|nightcore|8d|"
    r"demo|re-?recorded|tribute|originally performed|in the style of|a cappella|acapella)\b",
    re.I,
)


def _variants(s: str) -> set[str]:
    return {m.lower() for m in _VARIANT.findall(s)}


def best_match(results: list[dict], title: str, artist: str, duration_s: int | None = None
               ) -> tuple[dict | None, str]:
    """Return (track, "") or (None, reason). Reasons feed data/unmatched.tsv."""
    want_t, want_a = norm_title(title), norm_artist(artist)
    allowed = _variants(title)  # a live/remix version is fine only if the Apple title says so
    named, variant_only, off_duration = [], False, None
    for tr in results:
        if not (tr and tr.get("name") and tr.get("artists")):
            continue
        got_t = norm_title(tr["name"])
        artists = {norm_artist(a["name"]) for a in tr["artists"]}
        if want_a not in artists or not got_t or not want_t:
            continue
        exact = got_t == want_t
        if not exact and not (got_t.startswith(want_t) or want_t.startswith(got_t)):
            continue
        extra = _variants(tr["name"] + " " + (tr.get("album") or {}).get("name", "")) - allowed
        if extra:
            variant_only = True
            continue
        gap = abs(tr.get("duration_ms", 0) / 1000 - duration_s) if duration_s and tr.get("duration_ms") else 0
        if gap > DURATION_TOLERANCE_S:
            off_duration = gap if off_duration is None else min(off_duration, gap)
            continue
        # rank: exact title, then explicit over clean, then closest duration
        named.append(((0 if exact else 1, 0 if tr.get("explicit") else 1, gap), tr))
    if named:
        return min(named, key=lambda x: x[0])[1], ""
    if off_duration is not None:
        return None, f"duration off by {off_duration:.0f}s"
    if variant_only:
        return None, "only live/remix/cover versions found"
    return None, "not found"


def _q(s: str) -> str:
    return s.replace('"', " ").strip()


def search_all(sp, store, rows: list[dict], label: str = "match") -> dict[str, dict]:
    """Search Spotify for every row not searched before; returns all match results by song key.

    Results are shared through match_results, so a song searched by one tool is never searched again.
    """
    state = store.match_results()
    pending: dict[str, dict] = {}
    todo = list({key(r["title"], r["artist"] or ""): r for r in rows
                 if key(r["title"], r["artist"] or "") not in state}.values())
    print(f"[{label}] {len(rows) - len(todo):,} already searched, {len(todo):,} to go")
    for i, r in enumerate(todo, 1):
        t, a = r["title"], r["artist"] or ""
        clean_t, fa = _FEAT.sub("", t).strip(), first_artist(a)
        hit, reason = None, "not found"
        for q in (f'track:"{_q(clean_t)}" artist:"{_q(fa)}"', f"{_q(clean_t)} {_q(fa)}"):
            res = sp.search(q=q, type="track", limit=10)["tracks"]["items"]
            hit, why = best_match(res, t, a, _duration(r))
            if hit:
                break
            if reason == "not found":
                reason = why
        state[key(t, a)] = pending[key(t, a)] = (
            {"uri": hit["uri"], "name": hit["name"], "artist": hit["artists"][0]["name"],
             "explicit": bool(hit.get("explicit"))}
            if hit else {"uri": None, "reason": reason}
        )
        _progress()
        if i % 100 == 0 or i == len(todo):
            store.save_matches(pending)
            pending.clear()
            found = sum(bool(v and v.get("uri")) for v in state.values())
            print(f"  {i:,}/{len(todo):,} searched · {found:,} matched so far")
    return state


def match(sp, store, missing: list[dict]) -> list[str]:
    state = search_all(sp, store, missing)
    uris, matched_rows, unmatched_rows = [], [], []
    for r in missing:
        v = state.get(key(r["title"], r["artist"] or "")) or {}
        if v.get("uri"):
            uris.append(v["uri"])
            matched_rows.append([r["title"], r["artist"], v["name"], v["artist"], v["uri"]])
        else:
            unmatched_rows.append([r["title"], r["artist"], r["album"], v.get("reason", "not found")])
    with MATCHES_TSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["apple_title", "apple_artist", "spotify_title", "spotify_artist", "uri"])
        w.writerows(matched_rows)
    with UNMATCHED_TSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["title", "artist", "album", "reason"])
        w.writerows(unmatched_rows)
    uris = list(dict.fromkeys(uris))  # several Apple rows can resolve to one Spotify track
    print(f"[match] {len(uris):,} matched, {len(unmatched_rows):,} unmatched -> {UNMATCHED_TSV.name}")
    return uris


def apply(sp, store, uris: list[str]) -> None:
    playlists = store.managed_playlists()
    added = store.added_uris()
    done = set(added)
    todo = [u for u in uris if u not in done]
    print(f"[apply] {len(added):,} already added, {len(todo):,} to add")
    me = sp.current_user()["id"]
    while todo:
        part = len(added) // PLAYLIST_CAP
        while len(playlists) <= part:
            n = len(playlists) + 1
            pl = sp.user_playlist_create(me, f"{PLAYLIST_PREFIX} ({n})", public=False,
                                         description="Songs from Apple Music that weren't in Spotify yet.")
            store.add_playlist(pl["id"], f"{PLAYLIST_PREFIX} ({n})")
            playlists.append(pl["id"])
            print(f"  created playlist {PLAYLIST_PREFIX} ({n})")
        room = PLAYLIST_CAP - len(added) % PLAYLIST_CAP
        batch, todo = todo[:min(100, room)], todo[min(100, room):]
        sp.playlist_add_items(playlists[part], batch)
        store.add_tracks(playlists[part], batch)  # recorded right after Spotify accepts them
        _progress()
        added.extend(batch)
        if len(added) % 1000 < len(batch):
            print(f"  {len(added):,} added")
    print(f"[apply] done: {len(added):,} songs across {len(playlists)} playlist(s)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="add matched songs to playlists")
    ap.add_argument("--refresh", action="store_true", help="re-read the Spotify library")
    ap.add_argument("--import-json", action="store_true",
                    help="one-off: load progress files from older versions (data/*.json) into Postgres")
    args = ap.parse_args()

    from store import PgStore, import_json

    store = PgStore()
    if args.import_json:
        print(f"[import] {import_json(store, DATA)}")
        return

    if not store.try_lock():
        sys.exit("Another add_missing.py run is already going. Let it finish, or stop it, before starting "
                 "another: two runs at once double the requests and can get the app blocked by Spotify.")

    run_id = store.start_run("apply" if args.apply else "dry-run")
    stats: dict = {}
    try:
        _start_heartbeat()
        sp = client()
        have = snapshot(sp, store, args.refresh)
        missing = diff(read_apple(), have)
        uris = match(sp, store, missing)
        stats = {"library": len(have), "missing": len(missing), "matched": len(uris)}
        if args.apply:
            apply(sp, store, uris)
            stats["added_total"] = len(store.added_uris())
        else:
            print("\nDry run: nothing changed in Spotify. Check data/matches.tsv, then rerun with --apply.")
    except RateLimitTooLong as e:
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
