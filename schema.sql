-- Vibe Engine state store (PostgreSQL 18). Safe to run more than once.
-- Spotify is a projection of this state: the scripts record what they read,
-- matched and wrote here, so a stopped run resumes and every run is logged.

-- Songs already in Spotify (Liked Songs + owned playlists), by normalised key.
CREATE TABLE IF NOT EXISTS library_snapshot (
    song_key  text PRIMARY KEY,                    -- "normalised title|first artist"
    taken_at  timestamptz NOT NULL DEFAULT now()
);

-- One row per missing song searched: a match, or the reason there isn't one.
CREATE TABLE IF NOT EXISTS match_results (
    song_key        text PRIMARY KEY,
    spotify_uri     text,
    spotify_title   text,
    spotify_artist  text,
    explicit        boolean,
    reason          text,                          -- null when matched
    searched_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT match_or_reason CHECK ((spotify_uri IS NULL) <> (reason IS NULL))
);

-- Playlists this tool created and is the only writer to.
CREATE TABLE IF NOT EXISTS managed_playlists (
    playlist_id  text PRIMARY KEY,
    name         text NOT NULL,
    position     int  NOT NULL UNIQUE,            -- 1 for "(1)", 2 for "(2)", ...
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- Every track added, in order, so --apply resumes exactly where it stopped.
CREATE TABLE IF NOT EXISTS added_tracks (
    spotify_uri  text PRIMARY KEY,
    playlist_id  text NOT NULL REFERENCES managed_playlists (playlist_id),
    seq          bigint GENERATED ALWAYS AS IDENTITY,
    added_at     timestamptz NOT NULL DEFAULT now()
);

-- Run log: one row per invocation.
CREATE TABLE IF NOT EXISTS runs (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    command      text NOT NULL,
    status       text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    stats        jsonb NOT NULL DEFAULT '{}'::jsonb,
    started_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz
);

-- Liked Songs only (save_favorites.py): what is already liked, by key and by track.
CREATE TABLE IF NOT EXISTS liked_snapshot (
    spotify_uri  text PRIMARY KEY,
    song_key     text NOT NULL,
    taken_at     timestamptz NOT NULL DEFAULT now()
);

-- Every Apple Music Favorite saved to Liked Songs, so a stopped run resumes.
CREATE TABLE IF NOT EXISTS liked_saves (
    spotify_uri  text PRIMARY KEY,
    saved_at     timestamptz NOT NULL DEFAULT now()
);
