"""Importing a Spotify playlist: find its songs in the catalog (same track, or another release of the same song),
and add the ones the dataset doesn't have, without audio data."""
import re

from core import spotify_api as spotify
from core.sql import execute, get_db, insert_rows, query


def _base_title(name):
    """'Song - Remastered 2011' / 'Song (feat. X)' -> 'Song', for matching other releases of the same song."""
    return re.split(r" - | \(| \[", name or "", maxsplit=1)[0].strip()


def _like_escape(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def match_catalog(songs):
    """Find Spotify songs in our catalog. songs: [(position, spotify_id, title, first artist)].
    Returns {position: (track_id, how)} with how = "exact", "title" or "no data". One query over a temporary table:
      1. the same Spotify track ID, if that track has audio data;
      2. else the same song on another release that has audio data: same base title (ignoring " - Remastered",
         " (feat. ...)") by the same artist, preferring the exact title, then the most popular version;
      3. else the same track ID added earlier from Spotify without audio data.
    Songs found by none of these aren't in the table yet (add_spotify_tracks adds them)."""
    db = get_db()
    with db.cursor() as cur:
        cur.execute("DROP TEMPORARY TABLE IF EXISTS tmp_import")
        cur.execute("""CREATE TEMPORARY TABLE tmp_import (
                           pos        INT PRIMARY KEY,
                           spotify_id CHAR(22) CHARACTER SET ascii COLLATE ascii_bin,
                           name       VARCHAR(512),
                           base_name  VARCHAR(512),
                           like_dash  VARCHAR(600),
                           like_paren VARCHAR(600),
                           artist     VARCHAR(512)
                       ) DEFAULT CHARSET=utf8mb4""")
        cur.executemany("INSERT INTO tmp_import VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        [(pos, sid, name[:512], _base_title(name)[:512], _like_escape(_base_title(name)) + " - %",
                          _like_escape(_base_title(name)) + " (%", artist[:512]) for pos, sid, name, artist in songs])
    rows = query("""
        SELECT x.pos,
               CASE WHEN e.tempo > 0 THEN e.track_id END AS exact_id,
               (SELECT t.track_id
                FROM artists a
                JOIN track_artists ta ON ta.artist_id = a.artist_id
                JOIN tracks t ON t.track_id = ta.track_id
                WHERE a.name = x.artist AND t.tempo > 0
                  AND (t.name = x.name OR t.name = x.base_name
                       OR t.name LIKE x.like_dash OR t.name LIKE x.like_paren)
                ORDER BY t.name = x.name DESC, t.popularity DESC, t.track_id
                LIMIT 1) AS title_id,
               e.track_id AS known_id
        FROM tmp_import x
        LEFT JOIN tracks e ON e.track_id = x.spotify_id
        ORDER BY x.pos""")
    found = {}
    for r in rows:
        if r["exact_id"]:
            found[r["pos"]] = (r["exact_id"], "exact")
        elif r["title_id"]:
            found[r["pos"]] = (r["title_id"], "title")
        elif r["known_id"]:
            found[r["pos"]] = (r["known_id"], "no data")
    return found


def _next_id(table, column):
    return (query(f"SELECT COALESCE(MAX({column}), 0) + 1 AS n FROM {table}", one=True)["n"])


def add_spotify_tracks(objs):
    """Add songs that aren't in the catalog, from Spotify's track objects: title, artists, album, length.
    They get source = 'spotify' and no audio features (NULL), so they can sit in playlists and be exported,
    but every ranking / averaging query (which all require tempo > 0) leaves them out."""
    if not objs:
        return
    # artists: reuse one with the same name, else add it (the dataset's artist ids aren't auto-increment)
    names = list(dict.fromkeys(a.get("name") or "" for t in objs for a in (t.get("artists") or []) if a.get("name")))
    artist_ids = {}
    if names:
        for r in query("SELECT name, MIN(artist_id) AS artist_id FROM artists WHERE name IN ("
                       + ", ".join(["%s"] * len(names)) + ") GROUP BY name", names):
            artist_ids[r["name"]] = r["artist_id"]
        new = [n for n in names if n not in artist_ids]
        if new:
            start = _next_id("artists", "artist_id")
            artist_ids.update({n: start + i for i, n in enumerate(new)})
            insert_rows("artists", ("artist_id", "name"), [(artist_ids[n], n[:512]) for n in new])
    # albums: reuse one with the same name and main artist, else add it
    album_ids, next_album = {}, None
    for t in objs:
        album = (t.get("album") or {}).get("name")
        main = artist_ids.get(((t.get("artists") or [{}])[0] or {}).get("name"))
        if not album or (album, main) in album_ids:
            continue
        row = query("SELECT album_id FROM albums WHERE name = %s AND artist_id <=> %s LIMIT 1", (album[:512], main),
                    one=True)
        if row is None:
            next_album = next_album or _next_id("albums", "album_id")
            execute("INSERT INTO albums (album_id, name, artist_id) VALUES (%s, %s, %s)", (next_album, album[:512], main))
            row, next_album = {"album_id": next_album}, next_album + 1
        album_ids[album, main] = row["album_id"]
    insert_rows("tracks", ("track_id", "name", "album_id", "popularity", "duration_ms", "explicit", "release_year",
                           "source"),
                [(t["id"], (t.get("name") or "?")[:512],
                  album_ids.get(((t.get("album") or {}).get("name"),
                                 artist_ids.get(((t.get("artists") or [{}])[0] or {}).get("name")))),
                  t.get("popularity"), t.get("duration_ms"), bool(t.get("explicit")), spotify.release_year(t), "spotify")
                 for t in objs], ignore=True)
    pairs = list(dict.fromkeys((t["id"], artist_ids[a["name"]]) for t in objs
                               for a in (t.get("artists") or []) if a.get("name") in artist_ids))
    insert_rows("track_artists", ("track_id", "artist_id"), pairs, ignore=True)
