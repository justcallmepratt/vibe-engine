"""State store for Vibe Engine: local PostgreSQL, with an in-memory twin for tests.

Both classes expose the same methods, so the scripts never know which one they have.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

SCHEMA = Path(__file__).parent / "schema.sql"
DEFAULT_DSN = "postgresql://localhost:5433/vibe_engine"


class MemoryStore:
    """Dict-backed store with the same behaviour as PgStore. Used by the offline tests."""

    def __init__(self):
        self.library: set[str] = set()
        self.matches: dict[str, dict] = {}
        self.playlists: list[str] = []
        self.added: list[str] = []
        self.added_to: dict[str, str] = {}
        self.runs: list[dict] = []
        self.liked: dict[str, str] = {}
        self.saves: list[str] = []

    def library_keys(self) -> set[str]:
        return set(self.library)

    def save_library(self, keys: set[str]) -> None:
        self.library = set(keys)

    def match_results(self) -> dict[str, dict]:
        return dict(self.matches)

    def save_matches(self, batch: dict[str, dict]) -> None:
        self.matches.update(batch)

    def managed_playlists(self) -> list[str]:
        return list(self.playlists)

    def add_playlist(self, playlist_id: str, name: str) -> None:
        self.playlists.append(playlist_id)

    def added_uris(self) -> list[str]:
        return list(self.added)

    def add_tracks(self, playlist_id: str, uris: list[str]) -> None:
        for u in uris:
            if u not in self.added_to:
                self.added.append(u)
                self.added_to[u] = playlist_id

    def liked_tracks(self) -> dict[str, str]:
        return dict(self.liked)

    def save_liked(self, tracks: dict[str, str]) -> None:
        self.liked = dict(tracks)

    def saved_favorites(self) -> list[str]:
        return list(self.saves)

    def add_saved_favorites(self, uris: list[str]) -> None:
        self.saves.extend(u for u in uris if u not in self.saves)

    def try_lock(self) -> bool:
        if getattr(self, "_locked", False):
            return False
        self._locked = True
        return True

    def start_run(self, command: str) -> int:
        self.runs.append({"command": command, "status": "running", "stats": {}})
        return len(self.runs)

    def finish_run(self, run_id: int, status: str, stats: dict) -> None:
        self.runs[run_id - 1].update(status=status, stats=stats)


class PgStore:
    """PostgreSQL store. DATABASE_URL overrides the local default on port 5433."""

    def __init__(self, dsn: str | None = None):
        import psycopg

        self.conn = psycopg.connect(dsn or os.environ.get("DATABASE_URL", DEFAULT_DSN), autocommit=True)
        self.conn.execute(SCHEMA.read_text())

    def library_keys(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT song_key FROM library_snapshot")}

    def save_library(self, keys: set[str]) -> None:
        with self.conn.transaction():
            self.conn.execute("TRUNCATE library_snapshot")
            with self.conn.cursor().copy("COPY library_snapshot (song_key) FROM STDIN") as cp:
                for k in keys:
                    cp.write_row((k,))

    def match_results(self) -> dict[str, dict]:
        out = {}
        for k, uri, title, artist, explicit, reason in self.conn.execute(
            "SELECT song_key, spotify_uri, spotify_title, spotify_artist, explicit, reason FROM match_results"
        ):
            out[k] = ({"uri": uri, "name": title, "artist": artist, "explicit": explicit}
                      if uri else {"uri": None, "reason": reason})
        return out

    def save_matches(self, batch: dict[str, dict]) -> None:
        rows = [
            (k, v.get("uri"), v.get("name"), v.get("artist"), v.get("explicit"),
             None if v.get("uri") else (v.get("reason") or "not found"))
            for k, v in batch.items()
        ]
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO match_results
                     (song_key, spotify_uri, spotify_title, spotify_artist, explicit, reason)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (song_key) DO UPDATE SET
                     spotify_uri = EXCLUDED.spotify_uri, spotify_title = EXCLUDED.spotify_title,
                     spotify_artist = EXCLUDED.spotify_artist, explicit = EXCLUDED.explicit,
                     reason = EXCLUDED.reason, searched_at = now()""",
                rows,
            )

    def managed_playlists(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT playlist_id FROM managed_playlists ORDER BY position")]

    def add_playlist(self, playlist_id: str, name: str) -> None:
        self.conn.execute(
            """INSERT INTO managed_playlists (playlist_id, name, position)
               VALUES (%s, %s, (SELECT coalesce(max(position), 0) + 1 FROM managed_playlists))""",
            (playlist_id, name),
        )

    def added_uris(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT spotify_uri FROM added_tracks ORDER BY seq")]

    def add_tracks(self, playlist_id: str, uris: list[str]) -> None:
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO added_tracks (spotify_uri, playlist_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                [(u, playlist_id) for u in uris],
            )

    def liked_tracks(self) -> dict[str, str]:
        """Liked Songs as {spotify_uri: song_key}."""
        return dict(self.conn.execute("SELECT spotify_uri, song_key FROM liked_snapshot"))

    def save_liked(self, tracks: dict[str, str]) -> None:
        with self.conn.transaction():
            self.conn.execute("TRUNCATE liked_snapshot")
            with self.conn.cursor().copy("COPY liked_snapshot (spotify_uri, song_key) FROM STDIN") as cp:
                for uri, k in tracks.items():
                    cp.write_row((uri, k))

    def saved_favorites(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT spotify_uri FROM liked_saves ORDER BY saved_at, spotify_uri")]

    def add_saved_favorites(self, uris: list[str]) -> None:
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.executemany("INSERT INTO liked_saves (spotify_uri) VALUES (%s) ON CONFLICT DO NOTHING",
                            [(u,) for u in uris])

    LOCK_KEY = 7_342_001  # any fixed number; one Spotify run (any tool) per database at a time

    def try_lock(self) -> bool:
        """Session-level advisory lock: released automatically when the run's connection closes."""
        return self.conn.execute("SELECT pg_try_advisory_lock(%s)", (self.LOCK_KEY,)).fetchone()[0]

    def start_run(self, command: str) -> int:
        return self.conn.execute("INSERT INTO runs (command) VALUES (%s) RETURNING id", (command,)).fetchone()[0]

    def finish_run(self, run_id: int, status: str, stats: dict) -> None:
        self.conn.execute(
            "UPDATE runs SET status = %s, stats = %s::jsonb, finished_at = now() WHERE id = %s",
            (status, json.dumps(stats), run_id),
        )


def import_json(store, data_dir: Path) -> dict:
    """Load the JSON progress files written by earlier versions, so no searching is lost."""
    counts = {}
    lib = data_dir / "spotify_library.json"
    if lib.exists():
        keys = set(json.loads(lib.read_text())["keys"])
        store.save_library(keys)
        counts["library"] = len(keys)
    ms = data_dir / "match_state.json"
    if ms.exists():
        raw = json.loads(ms.read_text())
        batch = {k: (v if v and v.get("uri") else {"uri": None, "reason": (v or {}).get("reason") or "not found"})
                 for k, v in raw.items()}
        store.save_matches(batch)
        counts["matches"] = len(batch)
    ap = data_dir / "apply_state.json"
    if ap.exists() and json.loads(ap.read_text()).get("playlists"):
        raise SystemExit("apply_state.json lists created playlists; import those by hand, not automatically.")
    return counts
