"""Playlists: access checks, their vibe (target sound, genres, era, languages) and the songs that match it."""
from flask import abort, session

from core import vibes
from core.catalog import available_languages, catalog_stats, genre_stats, years_loaded
from core.sql import ARTISTS_OF, CAN_EDIT, GENRES_OF, TRACK_ORDER, execute, insert_rows, query


def my_playlists():
    return query(f"""
        SELECT p.playlist_id, p.name FROM playlists p
        WHERE {CAN_EDIT}
        ORDER BY p.name, p.playlist_id""", (session["user_id"], session["user_id"]))


def playlist_or_404(playlist_id):
    """Fetch a playlist the current user owns or collaborates on."""
    pl = query(f"""
        SELECT p.*, g.name AS genre, u.username AS owner
        FROM playlists p
        LEFT JOIN genres g ON g.genre_id = p.genre_id
        JOIN users u ON u.user_id = p.owner_id
        WHERE p.playlist_id = %s AND {CAN_EDIT}""",
               (playlist_id, session["user_id"], session["user_id"]), one=True)
    if pl is None:
        abort(404)
    return pl


def required_genres(playlist_id):
    return [r["genre_id"] for r in query(
        "SELECT genre_id FROM playlist_genres WHERE playlist_id = %s AND required", (playlist_id,))]


def set_target(playlist_id, target):
    cols = ", ".join(f"target_{f} = %s" for f in vibes.FEATURES)
    execute(f"UPDATE playlists SET {cols} WHERE playlist_id = %s",
            [target[f] for f in vibes.FEATURES] + [playlist_id])


def apply_vibe(playlist_id, prompt, genre_id=None):
    """Match a vibe prompt and store its target, era and genre weights on the playlist. Returns the match or None."""
    era = vibes.parse_era(prompt) or (None, None)
    execute("UPDATE playlists SET era_start = %s, era_end = %s WHERE playlist_id = %s", (*era, playlist_id))
    genre_ids = {r["name"]: r["genre_id"] for r in query("SELECT genre_id, name FROM genres")}
    match = vibes.match_vibe(prompt, genre_ids.keys())
    required = {genre_ids[name] for name in (match or {}).get("required", ())}
    if genre_id:
        required.add(int(genre_id))
    if match is None and not required:
        return None
    match = match or {"target": None, "genres": {}, "matches": [], "shift": {}, "modifiers": []}
    summary = ", ".join([f"{name} {share:.0%}" for name, share in match["matches"]]
                        + [f"+{word}" for word in match["modifiers"]]) or "genre average"
    execute("UPDATE playlists SET vibe_prompt = %s, vibe_matches = %s WHERE playlist_id = %s",
            (prompt[:255], summary[:255], playlist_id))
    # with a required genre, put the mood on that genre's own scale ("calm" jazz, not calm-for-everything);
    # modifier words ("intense") shift it on the same scale
    set_target(playlist_id, vibes.relative_target(match["target"], catalog_stats(), genre_stats(required),
                                                  match["shift"]))

    weights = {genre_ids[name]: w for name, w in match["genres"].items() if name in genre_ids}
    for gid in required:
        weights[gid] = max(weights.get(gid, 0), 1.0)
    execute("DELETE FROM playlist_genres WHERE playlist_id = %s", (playlist_id,))
    insert_rows("playlist_genres", ("playlist_id", "genre_id", "weight", "required"),
                [(playlist_id, gid, w, gid in required) for gid, w in weights.items()])
    return match


def ensure_target(pl):
    """Playlists made without a vibe start from the average sound of their genre (or of the whole catalog)."""
    if pl["target_energy"] is not None:
        return pl
    stats = genre_stats([pl["genre_id"]]) if pl["genre_id"] else None
    if stats:
        set_target(pl["playlist_id"], vibes.relative_target(None, catalog_stats(), stats))
        execute("""INSERT INTO playlist_genres (playlist_id, genre_id, weight, required) VALUES (%s, %s, 1.0, TRUE)
                   ON DUPLICATE KEY UPDATE required = TRUE""", (pl["playlist_id"], pl["genre_id"]))
    else:
        set_target(pl["playlist_id"], {f: mean for f, (mean, _) in catalog_stats().items()})
    return playlist_or_404(pl["playlist_id"])


def playlist_languages(playlist_id):
    return [r["language"] for r in query(
        "SELECT language FROM playlist_languages WHERE playlist_id = %s ORDER BY language", (playlist_id,))]


def set_languages(playlist_id, languages):
    languages = [lang for lang in languages if lang in available_languages()]
    execute("DELETE FROM playlist_languages WHERE playlist_id = %s", (playlist_id,))
    insert_rows("playlist_languages", ("playlist_id", "language"), [(playlist_id, lang) for lang in languages])


def playlist_era(pl):
    if pl["era_start"] is None and pl["era_end"] is None:
        return None
    return (pl["era_start"] or 1900, pl["era_end"] or 2100)


def recommend(pl, limit=10, pool=None):
    """Best-matching songs for a playlist. With `pool`, return one random song from the top `pool` instead."""
    target = {f: pl[f"target_{f}"] for f in vibes.FEATURES}
    weights = {r["genre_id"]: r["weight"] for r in query(
        "SELECT genre_id, weight FROM playlist_genres WHERE playlist_id = %s AND weight > 0",
        (pl["playlist_id"],))}
    era = playlist_era(pl) if years_loaded() else None
    required = required_genres(pl["playlist_id"])
    stats = vibes.scoring_stats(catalog_stats(), genre_stats(required))
    rank, params = vibes.rank_sql(target, weights, stats, session["user_id"], pl["playlist_id"],
                                  pool or limit * 3, era, playlist_languages(pl["playlist_id"]), required)
    rows = query(f"""
        SELECT r.score, t.track_id, t.name, t.popularity, t.duration_ms, t.energy, t.danceability,
               t.valence, t.acousticness, t.tempo, t.release_year, al.name AS album,
               {ARTISTS_OF} AS artists, {GENRES_OF} AS genres
        FROM ({rank}) AS r
        JOIN tracks t ON t.track_id = r.track_id
        LEFT JOIN albums al ON al.album_id = t.album_id
        ORDER BY {'RAND() LIMIT 1' if pool else 'r.score, t.track_id'}""", params)
    if pool:
        return rows[0] if rows else None
    seen, picks = set(), []  # the dataset has the same song under several IDs; show each once
    for r in rows:
        key = (r["name"].lower(), r["artists"])
        if key not in seen:
            seen.add(key)
            picks.append(r)
    return picks[:limit]


def add_tracks(playlist_id, track_ids):
    insert_rows("playlist_tracks", ("playlist_id", "track_id", "added_by"),
                [(playlist_id, tid, session["user_id"]) for tid in track_ids], ignore=True)


def ordered_track_ids(playlist_id):
    """The playlist's song ids in playlist order (see TRACK_ORDER)."""
    return [r["track_id"] for r in query(f"""
        SELECT pt.track_id FROM playlist_tracks pt WHERE pt.playlist_id = %s
        ORDER BY {TRACK_ORDER}""", (playlist_id,))]
