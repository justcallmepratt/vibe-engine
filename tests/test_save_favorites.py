"""Offline tests for save_favorites.py: a fake Spotify client, an in-memory store, and Postgres when set."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import add_missing as am  # noqa: E402
import save_favorites as sf  # noqa: E402
from store import MemoryStore  # noqa: E402

tmp = Path(tempfile.mkdtemp())
sf.MISSING_TSV, sf.MATCHES_TSV, sf.UNMATCHED_TSV = tmp / "m.tsv", tmp / "ok.tsv", tmp / "no.tsv"


def T(name, artist, uri, ms=200_000):
    return {"name": name, "artists": [{"name": artist}], "uri": uri, "duration_ms": ms,
            "explicit": False, "album": {"name": "Album"}}


class FakeSP:
    """Liked Songs over two pages, a tiny search index, and a record of every save."""

    def __init__(self, liked, index):
        self.liked, self.index, self.saved, self.searches = liked, index, [], 0

    def current_user_saved_tracks(self, limit=50):
        return {"items": [{"track": t} for t in self.liked[:2]], "next": "p2"}

    def next(self, page):
        return {"items": [{"track": t} for t in self.liked[2:]], "next": None}

    def search(self, q, type, limit):
        self.searches += 1
        return {"tracks": {"items": [t for t in self.index if t["name"].lower() in q.lower()]}}


liked_tracks = [T("Levels", "Avicii", "spotify:track:levels"), T("Titanium", "David Guetta", "spotify:track:titan"),
                T("Clarity", "Zedd", "spotify:track:clarity")]
index = [T("Animals", "Martin Garrix", "spotify:track:animals"), T("Animals", "Maroon 5", "spotify:track:m5"),
         T("Lean On", "Major Lazer", "spotify:track:lean"),
         T("Clarity", "Zedd", "spotify:track:clarity")]
favorites = [
    {"title": "Levels", "artist": "Avicii", "album": "", "duration_s": "200"},           # already liked
    {"title": "Titanium (feat. Sia)", "artist": "David Guetta", "album": "", "duration_s": "200"},  # liked, feat. stripped
    {"title": "Animals", "artist": "Martin Garrix", "album": "", "duration_s": "200"},   # to save
    {"title": "Animals", "artist": "Martin Garrix", "album": "", "duration_s": "200"},   # duplicate row
    {"title": "Lean On (feat. MØ & DJ Snake)", "artist": "Major Lazer", "album": "", "duration_s": "201"},  # to save
    {"title": "Unknown Song", "artist": "Nobody", "album": "", "duration_s": "200"},      # unmatched
]


def run(store):
    sp = FakeSP(liked_tracks, index)
    tracks = sf.liked(sp, store, refresh=False)
    assert set(tracks) == {"spotify:track:levels", "spotify:track:titan", "spotify:track:clarity"}
    assert sf.liked(FakeSP([], []), store, refresh=False) == tracks  # cached, no re-read
    todo = sf.diff(favorites, set(tracks.values()))
    assert [r["title"] for r in todo] == ["Animals", "Lean On (feat. MØ & DJ Snake)", "Unknown Song"]
    # a song searched earlier by add_missing.py is not searched again
    store.save_matches({am.key("Unknown Song", "Nobody"): {"uri": None, "reason": "not found"}})
    uris = sf.match(sp, store, todo, set(tracks))
    assert uris == ["spotify:track:animals", "spotify:track:lean"], uris
    assert sp.searches == 2, sp.searches
    assert "not found" in sf.UNMATCHED_TSV.read_text()

    # save: batches, recorded as it goes, resumes after a stop, never re-saves
    many = [f"spotify:track:{i}" for i in range(95)]
    calls = []

    def flaky(sp_, batch):
        if len(calls) == 1 and not getattr(flaky, "failed", False):
            flaky.failed = True
            raise RuntimeError("stopped")
        calls.append(list(batch))

    try:
        sf.save(sp, store, many, saver=flaky)
        raise AssertionError("expected a stop")
    except RuntimeError:
        pass
    assert sorted(store.saved_favorites()) == sorted(many[:40])
    sf.save(sp, store, many, saver=flaky)
    assert [len(c) for c in calls] == [40, 40, 15], [len(c) for c in calls]
    assert sorted(sum(calls, [])) == sorted(many)
    assert sorted(store.saved_favorites()) == sorted(many)


run(MemoryStore())


# the saver: new endpoint first, old one only when the new one is missing

import spotipy  # noqa: E402


class SaverSP:
    def __init__(self, status=None):
        self.status, self.put, self.legacy = status, [], []

    def _put(self, url, **params):
        if self.status:
            raise spotipy.SpotifyException(self.status, -1, "nope")
        self.put.append((url, params))

    def current_user_saved_tracks_add(self, ids):
        self.legacy.append(ids)


s = SaverSP()
sf.save_to_library(s, ["spotify:track:a", "spotify:track:b"])
assert s.put == [("me/library", {"uris": "spotify:track:a,spotify:track:b"})] and not s.legacy
s = SaverSP(404)
sf.save_to_library(s, ["spotify:track:a"])
sf.save_to_library(s, ["spotify:track:b"])
assert s.legacy == [["a"], ["b"]]
try:
    sf.save_to_library(SaverSP(403), ["spotify:track:a"])  # a refusal is not hidden by the fallback
    raise AssertionError("expected 403 to raise")
except spotipy.SpotifyException as e:
    assert e.http_status == 403

dsn = os.environ.get("TEST_DATABASE_URL")
if dsn:
    from store import PgStore

    pg = PgStore(dsn)
    pg.conn.execute("TRUNCATE liked_snapshot, liked_saves, match_results")
    run(pg)
    pg.save_liked({"spotify:track:x": "x|y"})  # snapshot replaces, not appends
    assert pg.liked_tracks() == {"spotify:track:x": "x|y"}
    pg.conn.close()
    print("postgres favorites tests passed")
print("favorites tests passed")
