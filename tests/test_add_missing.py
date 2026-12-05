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

# apply: split across playlists at the cap, resumable
d = Path(tempfile.mkdtemp()); am.APPLY_STATE = d / "s.json"; am.PLAYLIST_CAP = 250
class FakeSP:
    def __init__(s): s.pl = {}
    def current_user(s): return {"id": "me"}
    def user_playlist_create(s, me, name, **k):
        i = f"p{len(s.pl)}"; s.pl[i] = []; return {"id": i}
    def playlist_add_items(s, pid, items):
        assert len(items) <= 100; s.pl[pid] += items
sp = FakeSP(); uris = [f"spotify:track:{i}" for i in range(600)]
am.apply(sp, uris[:300]); am.apply(sp, uris)  # second call resumes
sizes = [len(v) for v in sp.pl.values()]
assert sizes == [250, 250, 100], sizes
assert sum(sp.pl.values(), []) == uris
print("all tests passed")
