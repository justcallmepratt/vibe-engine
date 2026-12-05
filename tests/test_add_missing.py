import sys
import importlib.util, json, tempfile
from pathlib import Path
spec = importlib.util.spec_from_file_location("am", Path(__file__).resolve().parent.parent / "add_missing.py")
am = importlib.util.module_from_spec(spec); spec.loader.exec_module(am)

# normalising
assert am.key("Might Not Give Up (feat. Young Thug)", "A Boogie wit da Hoodie") == am.key("Might Not Give Up", "A Boogie wit da Hoodie")
assert am.key("Mr. Brightside - Remastered 2019", "The Killers") == am.key("Mr. Brightside", "The Killers")
assert am.key("Beyoncé Song", "Beyoncé & JAY-Z") == am.key("Beyonce Song", "Beyonce")
assert am.key("Ainvayi Ainvayi", "Salim–Sulaiman") != am.key("Other", "Salim–Sulaiman")
assert am.key("Animals", "Martin Garrix") != am.key("Animals", "Maroon 5")

# best_match
tr = lambda n, a, u="u": {"name": n, "artists": [{"name": x} for x in a], "uri": u}
res = [tr("Animals", ["Maroon 5"], "wrong"), tr("Animals - Radio Edit", ["Martin Garrix"], "right")]
bm = lambda *a: am.best_match(*a)[0]
assert bm(res, "Animals", "Martin Garrix")["uri"] == "right"
assert am.best_match([tr("Totally Different", ["Martin Garrix"])], "Animals", "Martin Garrix") == (None, "not found")
assert bm([None, tr("Yeah!", ["USHER", "Lil Jon"], "y")], "Yeah! (feat. Lil Jon & Ludacris)", "USHER")["uri"] == "y"
# research rules
def T(n, a, u, ms=None, explicit=False, album="Album"):
    d = tr(n, a, u); d["explicit"] = explicit; d["album"] = {"name": album}
    if ms: d["duration_ms"] = ms
    return d
# explicit beats clean
assert bm([T("WAP", ["Cardi B"], "clean"), T("WAP", ["Cardi B"], "exp", explicit=True)], "WAP (feat. Megan Thee Stallion)", "Cardi B", 187)["uri"] == "exp"
# live / remix / karaoke rejected unless Apple title asks for it
r = am.best_match([T("Levels - Live", ["Avicii"], "l"), T("Levels (Remix)", ["Avicii"], "r")], "Levels", "Avicii", 200)
assert r == (None, "only live/remix/cover versions found"), r
assert bm([T("Levels - Live", ["Avicii"], "l")], "Levels - Live", "Avicii")["uri"] == "l"
assert am.best_match([T("Hello", ["Adele"], "k", album="Karaoke Hits")], "Hello", "Adele")[0] is None
# duration: closest within 10s, otherwise queued with reason
assert bm([T("Song", ["X"], "far", 300_000), T("Song", ["X"], "near", 201_000)], "Song", "X", 200)["uri"] == "near"
assert am.best_match([T("Song", ["X"], "far", 300_000)], "Song", "X", 200) == (None, "duration off by 100s")
# no duration known -> still matches
assert bm([T("Song", ["X"], "a", 300_000)], "Song", "X", None)["uri"] == "a"

# apply: split across playlists at the cap, resumable (in-memory store)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from store import MemoryStore
am.PLAYLIST_CAP = 250
class FakeSP:
    def __init__(s): s.pl = {}
    def current_user(s): return {"id": "me"}
    def user_playlist_create(s, me, name, **k):
        i = f"p{len(s.pl)}"; s.pl[i] = []; return {"id": i}
    def playlist_add_items(s, pid, items):
        assert len(items) <= 100; s.pl[pid] += items
def check_apply(store):
    sp = FakeSP(); uris = [f"spotify:track:{i}" for i in range(600)]
    am.apply(sp, store, uris[:300]); am.apply(sp, store, uris)  # second call resumes
    assert [len(v) for v in sp.pl.values()] == [250, 250, 100], [len(v) for v in sp.pl.values()]
    assert sum(sp.pl.values(), []) == uris
    assert store.added_uris() == uris and len(store.managed_playlists()) == 3
check_apply(MemoryStore())

# one run at a time
m = MemoryStore(); assert m.try_lock() and not m.try_lock()

# a long Spotify wait ends the run; a short one is waited out
from urllib3 import HTTPResponse
Capped = am.capped_retry_class()
r = Capped(total=3, status=3, status_forcelist=(429,))
try:
    r.sleep_for_retry(HTTPResponse(status=429, headers={"Retry-After": "85855"}))
    raise AssertionError("expected RateLimitTooLong")
except am.RateLimitTooLong as e:
    assert e.seconds == 85855
assert r.sleep_for_retry(HTTPResponse(status=429, headers={"Retry-After": "0"})) in (True, False)
assert am.spotify_class().__name__ == "CappedSpotify"

# the same behaviour against real Postgres, when TEST_DATABASE_URL is set (CI sets it)
import os
dsn = os.environ.get("TEST_DATABASE_URL")
if dsn:
    from store import PgStore, import_json
    pg = PgStore(dsn)
    pg.conn.execute("TRUNCATE added_tracks, managed_playlists, match_results, library_snapshot, runs")
    check_apply(pg)
    pg.save_library({"a|x", "b|y"}); pg.save_library({"c|z"})  # snapshot replaces, not appends
    assert pg.library_keys() == {"c|z"}
    pg.save_matches({"c|z": {"uri": "spotify:track:1", "name": "C", "artist": "Z", "explicit": True},
                     "d|w": {"uri": None, "reason": "duration off by 40s"}})
    pg.save_matches({"d|w": {"uri": None, "reason": "not found"}})  # re-search overwrites
    assert pg.match_results()["d|w"] == {"uri": None, "reason": "not found"}
    assert pg.match_results()["c|z"]["explicit"] is True
    rid = pg.start_run("dry-run"); pg.finish_run(rid, "done", {"matched": 1})
    assert pg.conn.execute("SELECT status, stats->>'matched' FROM runs WHERE id = %s", (rid,)).fetchone() == ("done", "1")
    import tempfile, json as _j
    d = Path(tempfile.mkdtemp())
    (d / "spotify_library.json").write_text(_j.dumps({"keys": ["e|v"]}))
    (d / "match_state.json").write_text(_j.dumps({"e|v": None, "f|u": {"uri": "spotify:track:2", "name": "F", "artist": "U", "explicit": False}}))
    assert import_json(pg, d) == {"library": 1, "matches": 2}
    assert pg.match_results()["e|v"] == {"uri": None, "reason": "not found"}
    a, b = PgStore(dsn), PgStore(dsn)
    assert a.try_lock() and not b.try_lock()  # second run is refused
    a.conn.close()
    assert b.try_lock()  # released when the first run's connection closes
    b.conn.close()
    print("postgres store tests passed")
print("all tests passed")
