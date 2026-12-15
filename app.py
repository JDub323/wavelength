"""Wavelength web app (Flask + MySQL).

Run:  python app.py   then open db8.cse.nd.edu:5043
Connection settings live in config.py.
"""
import functools
import math
import os
import random
import re
from datetime import datetime

import pymysql
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import flow
import spotify
import vibes
from config import DB

app = Flask(__name__)
# random per start unless set, so logins reset when the app restarts
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32).hex()
# SHOW_SQL=1 shows the SQL each page ran at the bottom of the page (for demos/debugging)
SHOW_SQL = os.environ.get("SHOW_SQL") == "1"

# artists / genres of a track, as one comma-separated string (used inside SELECT lists)
ARTISTS_OF = """(SELECT GROUP_CONCAT(a.name ORDER BY a.name SEPARATOR ', ')
                 FROM track_artists ta JOIN artists a ON a.artist_id = ta.artist_id
                 WHERE ta.track_id = t.track_id)"""
GENRES_OF = """(SELECT GROUP_CONCAT(gg.name ORDER BY gg.name SEPARATOR ', ')
                FROM track_genres tg JOIN genres gg ON gg.genre_id = tg.genre_id
                WHERE tg.track_id = t.track_id)"""


# ---------------------------------------------------------------- database helpers
def get_db():
    if "db" not in g:
        g.db = pymysql.connect(**DB, charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _log(sql, params):
    """Remember each statement so the page can show the SQL it ran (handy for the demo)."""
    shown = ["<password hash>" if isinstance(p, str) and p.startswith(("scrypt:", "pbkdf2:")) else p
             for p in params]
    g.setdefault("queries", []).append([" ".join(sql.split())[:900], [str(p) for p in shown]])


def query(sql, params=(), one=False):
    _log(sql, params)
    with get_db().cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return (rows[0] if rows else None) if one else list(rows)


def execute(sql, params=()):
    """Run an INSERT/UPDATE/DELETE, commit, and return the new row's id (for inserts)."""
    _log(sql, params)
    db = get_db()
    with db.cursor() as cur:
        cur.execute(sql, params)
        new_id = cur.lastrowid
    db.commit()
    return new_id


@app.after_request
def carry_sql_across_redirect(response):
    # A POST usually redirects; stash its SQL so the next page can still display it.
    if SHOW_SQL and response.status_code in (301, 302, 303) and g.get("queries"):
        session["pending_sql"] = g.queries[-4:]  # keep the session cookie under the 4 KB limit
    return response


@app.context_processor
def inject_globals():
    return {
        "me": session.get("username"),
        "show_sql": SHOW_SQL,
        "sql_log": lambda: session.pop("pending_sql", []) + g.get("queries", []),
    }


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "error")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def my_playlists():
    return query("""
        SELECT p.playlist_id, p.name FROM playlists p
        WHERE p.owner_id = %s
           OR p.playlist_id IN (SELECT playlist_id FROM playlist_collaborators WHERE user_id = %s)
        ORDER BY p.name""", (session["user_id"], session["user_id"]))


def playlist_or_404(playlist_id):
    """Fetch a playlist the current user owns or collaborates on."""
    pl = query("""
        SELECT p.*, g.name AS genre, u.username AS owner
        FROM playlists p
        LEFT JOIN genres g ON g.genre_id = p.genre_id
        JOIN users u ON u.user_id = p.owner_id
        WHERE p.playlist_id = %s
          AND (p.owner_id = %s OR EXISTS (SELECT 1 FROM playlist_collaborators c
                                          WHERE c.playlist_id = p.playlist_id AND c.user_id = %s))""",
               (playlist_id, session["user_id"], session["user_id"]), one=True)
    if pl is None:
        abort(404)
    return pl


# ---------------------------------------------------------------- auth: signup (INSERT) + login (SELECT)
USERNAME_RE = re.compile(r"^[a-z0-9_]{3,30}$")


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        display_name = request.form.get("display_name", "").strip()[:100] or username
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")

        if not USERNAME_RE.match(username):
            flash("Username must be 3-30 characters: letters, numbers, underscores.", "error")
        elif len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        elif query("SELECT 1 FROM users WHERE username = %s", (username,), one=True):
            flash(f"Username '{username}' is already taken.", "error")
        else:
            user_id = execute(
                "INSERT INTO users (username, password_hash, display_name) VALUES (%s, %s, %s)",
                (username, generate_password_hash(password), display_name))
            session.clear()
            session["user_id"], session["username"] = user_id, username
            flash(f"Welcome, {username}!", "ok")
            return redirect(url_for("home"))
    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        user = query("SELECT user_id, username, password_hash FROM users WHERE username = %s",
                     (username,), one=True)
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"], session["username"] = user["user_id"], user["username"]
            flash(f"Welcome back, {user['username']}!", "ok")
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home"))
        flash("Invalid username or password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out.", "ok")
    return redirect(url_for("login"))


# ---------------------------------------------------------------- home: playlists + "wrapped" feed
@app.route("/")
@login_required
def home():
    uid = session["user_id"]
    playlists = query("""
        SELECT p.playlist_id, p.name, g.name AS genre, COUNT(pt.track_id) AS n_tracks,
               (p.owner_id <> %s) AS shared
        FROM playlists p
        LEFT JOIN genres g ON g.genre_id = p.genre_id
        LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.playlist_id
        WHERE p.owner_id = %s
           OR p.playlist_id IN (SELECT playlist_id FROM playlist_collaborators WHERE user_id = %s)
        GROUP BY p.playlist_id
        ORDER BY p.created_at DESC""", (uid, uid, uid))

    wrapped = profile_data(uid)  # preview of the profile page's Wrapped

    # minutes per (friend, genre); the top genre per friend is picked below
    friend_rows = query("""
        SELECT u.user_id, u.username, u.display_name, g.name AS genre, SUM(lh.ms_played) AS ms
        FROM listening_history lh
        JOIN users u ON u.user_id = lh.user_id
        JOIN track_genres tg ON tg.track_id = lh.track_id
        JOIN genres g ON g.genre_id = tg.genre_id
        WHERE lh.user_id IN (
            SELECT friend_id FROM friendships WHERE user_id = %s AND status = 'accepted'
            UNION
            SELECT user_id FROM friendships WHERE friend_id = %s AND status = 'accepted')
        GROUP BY u.user_id, g.genre_id""", (uid, uid))
    friend_minutes = {r["user_id"]: r["minutes"] for r in query("""
        SELECT user_id, SUM(ms_played) DIV 60000 AS minutes FROM listening_history
        WHERE user_id IN (
            SELECT friend_id FROM friendships WHERE user_id = %s AND status = 'accepted'
            UNION
            SELECT user_id FROM friendships WHERE friend_id = %s AND status = 'accepted')
        GROUP BY user_id""", (uid, uid))}
    best = {}
    for r in friend_rows:
        if r["user_id"] not in best or r["ms"] > best[r["user_id"]]["ms"]:
            best[r["user_id"]] = r
    friend_feed = sorted(
        ({**r, "top_genre": r["genre"], "minutes": friend_minutes.get(uid_, 0)} for uid_, r in best.items()),
        key=lambda r: r["minutes"], reverse=True)[:12]

    friends = friends_of(uid)
    requests_in = query("""
        SELECT u.user_id, u.username, u.display_name FROM friendships f
        JOIN users u ON u.user_id = f.user_id
        WHERE f.friend_id = %s AND f.status = 'pending'""", (uid,))
    genres = query("SELECT genre_id, name FROM genres ORDER BY name")
    return render_template("home.html", playlists=playlists, wrapped=wrapped, friends=friends, requests_in=requests_in,
                           genres=genres, languages=available_languages())


# ---------------------------------------------------------------- vibes: prompt -> target, ranking, refinement
_catalog_stats = None


def catalog_stats():
    """{feature: (mean, std)} over the catalog, used to z-score the distance. Cached per process."""
    global _catalog_stats
    if _catalog_stats is None:
        cols = ", ".join(f"AVG({f}) AS {f}_mean, STDDEV_POP({f}) AS {f}_std" for f in vibes.FEATURES)
        row = query(f"SELECT {cols} FROM tracks WHERE tempo > 0", one=True)
        _catalog_stats = {f: (float(row[f"{f}_mean"]), float(row[f"{f}_std"])) for f in vibes.FEATURES}
    return _catalog_stats


_genre_stats = {}


def genre_stats(genre_ids):
    """{feature: (mean, std)} over the tracks in any of these genres (None for no genres). Cached per process."""
    key = tuple(sorted(genre_ids))
    if not key:
        return None
    if key not in _genre_stats:
        cols = ", ".join(f"AVG(t.{f}) AS {f}_mean, STDDEV_POP(t.{f}) AS {f}_std" for f in vibes.FEATURES)
        row = query(f"""SELECT {cols} FROM tracks t
                        WHERE t.tempo > 0 AND t.track_id IN (SELECT tg.track_id FROM track_genres tg
                                                             WHERE tg.genre_id IN ({', '.join(['%s'] * len(key))}))""",
                    key, one=True)
        if row[f"{next(iter(vibes.FEATURES))}_mean"] is None:
            return None
        _genre_stats[key] = {f: (float(row[f"{f}_mean"]), float(row[f"{f}_std"])) for f in vibes.FEATURES}
    return _genre_stats[key]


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
    if weights:
        execute("INSERT INTO playlist_genres (playlist_id, genre_id, weight, required) VALUES "
                + ", ".join(["(%s, %s, %s, %s)"] * len(weights)),
                [x for gid, w in weights.items() for x in (playlist_id, gid, w, gid in required)])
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


_languages = None


def available_languages():
    """Languages present in the catalog, most common first. Cached per process."""
    global _languages
    if _languages is None:
        _languages = [r["language"] for r in query(
            "SELECT language, COUNT(*) AS n FROM tracks WHERE language IS NOT NULL GROUP BY language ORDER BY n DESC")]
    return _languages


def playlist_languages(playlist_id):
    return [r["language"] for r in query(
        "SELECT language FROM playlist_languages WHERE playlist_id = %s ORDER BY language", (playlist_id,))]


def set_languages(playlist_id, languages):
    languages = [lang for lang in languages if lang in available_languages()]
    execute("DELETE FROM playlist_languages WHERE playlist_id = %s", (playlist_id,))
    if languages:
        execute("INSERT INTO playlist_languages (playlist_id, language) VALUES "
                + ", ".join(["(%s, %s)"] * len(languages)),
                [x for lang in languages for x in (playlist_id, lang)])


def years_loaded():
    """True once fetch_release_years.py has filled in at least some release years."""
    return query("SELECT 1 AS x FROM tracks WHERE release_year IS NOT NULL LIMIT 1", one=True) is not None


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
        ORDER BY {'RAND() LIMIT 1' if pool else 'r.score'}""", params)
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
    if track_ids:
        execute("INSERT IGNORE INTO playlist_tracks (playlist_id, track_id, added_by) VALUES "
                + ", ".join(["(%s, %s, %s)"] * len(track_ids)),
                [x for tid in track_ids for x in (playlist_id, tid, session["user_id"])])


# ---------------------------------------------------------------- playlists: INSERT / UPDATE / DELETE
@app.route("/playlists", methods=["POST"])
@login_required
def create_playlist():
    name = request.form.get("name", "").strip()[:100]
    genre_id = request.form.get("genre_id") or None
    vibe = request.form.get("vibe", "").strip()
    if not name:
        flash("Playlist needs a name.", "error")
        return redirect(url_for("home"))
    friend = None
    if request.form.get("blend_with", "").isdigit():
        friend = query("SELECT user_id, username FROM users WHERE user_id = %s",
                       (int(request.form["blend_with"]),), one=True)
        if friend is None or not are_friends(friend["user_id"], session["user_id"]):
            flash("You can only blend with a friend.", "error")
            return redirect(url_for("home"))
    playlist_id = execute("INSERT INTO playlists (owner_id, name, genre_id) VALUES (%s, %s, %s)",
                          (session["user_id"], name, genre_id))
    set_languages(playlist_id, request.form.getlist("languages"))
    msg = f"Created playlist '{name}'."
    if friend:
        msg += " " + start_blend(playlist_id, friend, use_target=not vibe)
    if vibe and not apply_vibe(playlist_id, vibe, genre_id):
        msg += " Couldn't read that vibe, so the feed will use the genre instead."
    flash(msg, "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


def _form_year(name):
    value = request.form.get(name, "").strip()
    return min(2100, max(1900, int(value))) if value.isdigit() else None


@app.route("/playlists/<int:playlist_id>/target", methods=["POST"])
@login_required
def edit_target(playlist_id):
    """Save the vibe sliders, era and languages a user set by hand."""
    playlist_or_404(playlist_id)
    target = {}
    for f in vibes.FEATURES:
        lo, hi = vibes.BOUNDS[f]
        try:
            target[f] = min(hi, max(lo, float(request.form[f])))
        except (KeyError, ValueError):
            abort(400)
    set_target(playlist_id, target)
    start, end = _form_year("era_start"), _form_year("era_end")
    if start and end and start > end:
        start, end = end, start
    execute("UPDATE playlists SET era_start = %s, era_end = %s WHERE playlist_id = %s", (start, end, playlist_id))
    set_languages(playlist_id, request.form.getlist("languages"))
    flash("Vibe updated.", "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


@app.route("/playlists/<int:playlist_id>")
@login_required
def playlist(playlist_id):
    pl = ensure_target(playlist_or_404(playlist_id))
    tracks = query(f"""
        SELECT t.track_id, t.name, al.name AS album, t.popularity, t.duration_ms, t.release_year,
               t.tempo, t.tempo > 0 AS has_audio, {flow.camelot_label_sql('t')} AS camelot,
               {ARTISTS_OF} AS artists, u.username AS added_by, pt.added_at
        FROM playlist_tracks pt
        JOIN tracks t ON t.track_id = pt.track_id
        LEFT JOIN albums al ON al.album_id = t.album_id
        LEFT JOIN users u ON u.user_id = pt.added_by
        WHERE pt.playlist_id = %s
        ORDER BY pt.position IS NULL, pt.position, pt.added_at DESC""", (playlist_id,))
    # how smoothly each song follows the one before it (same cost the Smooth button minimises)
    cost = flow.cost_matrix(query(*flow.cost_sql(playlist_id))) if len(tracks) > 1 else {}
    for prev, t in zip([None] + tracks, tracks):
        t["flow"] = cost.get((prev["track_id"], t["track_id"])) if prev else None
    flow_summary = flow.summary([t["track_id"] for t in tracks], cost) if cost else None
    collaborators = query("""
        SELECT u.user_id, u.username, u.display_name FROM playlist_collaborators c JOIN users u ON u.user_id = c.user_id
        WHERE c.playlist_id = %s ORDER BY u.username""", (playlist_id,))
    invitable = [f for f in friends_of(session["user_id"]) if f["user_id"] not in
                 {c["user_id"] for c in collaborators}] if pl["owner_id"] == session["user_id"] else []
    top_genres = query("""
        SELECT g.name, pg.weight, pg.required FROM playlist_genres pg JOIN genres g ON g.genre_id = pg.genre_id
        WHERE pg.playlist_id = %s AND (pg.weight > 0 OR pg.required)
        ORDER BY pg.required DESC, pg.weight DESC LIMIT 6""", (playlist_id,))
    genres = query("SELECT genre_id, name FROM genres ORDER BY name")
    return render_template("playlist.html", pl=pl, tracks=tracks, collaborators=collaborators, invitable=invitable,
                           genres=genres,
                           top_genres=top_genres, suggestions=recommend(pl, limit=10),
                           languages=available_languages(), chosen_languages=playlist_languages(playlist_id),
                           years_loaded=years_loaded(), flow_summary=flow_summary, rough=flow.ROUGH,
                           spotify_linked=spotify_link() is not None, spotify_export=query(
                               "SELECT spotify_playlist_id FROM playlist_exports WHERE playlist_id = %s AND user_id = %s",
                               (playlist_id, session["user_id"]), one=True))


@app.route("/playlists/<int:playlist_id>/edit", methods=["POST"])
@login_required
def edit_playlist(playlist_id):
    pl = playlist_or_404(playlist_id)
    name = request.form.get("name", "").strip()[:100]
    genre_id = request.form.get("genre_id") or None
    vibe = request.form.get("vibe", "").strip()
    if name:
        execute("UPDATE playlists SET name = %s, genre_id = %s WHERE playlist_id = %s",
                (name, genre_id, playlist_id))
        if vibe and vibe != (pl["vibe_prompt"] or ""):
            apply_vibe(playlist_id, vibe, genre_id)  # new vibe: start the target over
        else:
            if pl["genre_id"] and str(pl["genre_id"]) != str(genre_id or ""):
                execute("UPDATE playlist_genres SET required = FALSE WHERE playlist_id = %s AND genre_id = %s",
                        (playlist_id, pl["genre_id"]))
            if genre_id:
                execute("""INSERT INTO playlist_genres (playlist_id, genre_id, weight, required) VALUES (%s, %s, 1.0, TRUE)
                           ON DUPLICATE KEY UPDATE weight = GREATEST(weight, 1.0), required = TRUE""",
                        (playlist_id, genre_id))
        flash("Playlist updated.", "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


@app.route("/playlists/<int:playlist_id>/fill", methods=["POST"])
@login_required
def fill_playlist(playlist_id):
    pl = ensure_target(playlist_or_404(playlist_id))
    picks = recommend(pl, limit=10)
    add_tracks(playlist_id, [t["track_id"] for t in picks])
    flash(f"Added {len(picks)} songs that match the vibe.", "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


@app.route("/playlists/<int:playlist_id>/smooth", methods=["POST"])
@login_required
def smooth_playlist(playlist_id):
    """Reorder the playlist so each song flows into the next (key, tempo, energy, mood, loudness). See flow.py."""
    playlist_or_404(playlist_id)
    current = [r["track_id"] for r in query("""
        SELECT track_id FROM playlist_tracks WHERE playlist_id = %s
        ORDER BY position IS NULL, position, added_at DESC""", (playlist_id,))]
    if len(current) < 3:
        flash("Add at least 3 songs before smoothing.", "smooth error")
        return redirect(url_for("playlist", playlist_id=playlist_id, _anchor="songs"))
    cost = flow.cost_matrix(query(*flow.cost_sql(playlist_id)))
    scored = {a for a, _ in cost}
    unscored = [tid for tid in current if tid not in scored]  # no audio data: can't be placed, so they go last
    order, method = flow.best_order([tid for tid in current if tid in scored], cost)
    order += unscored
    execute("UPDATE playlist_tracks SET position = CASE track_id "
            + " ".join(["WHEN %s THEN %s"] * len(order)) + " END WHERE playlist_id = %s",
            [x for i, tid in enumerate(order) for x in (tid, i)] + [playlist_id])
    before, after = flow.summary(current, cost), flow.summary(order, cost)
    flash(f"Smoothed {len(order)} songs ({'exact' if method == 'exact' else 'best found'} order): "
          f"average transition {before['avg']:.1f} → {after['avg']:.1f}, "
          f"rough transitions {before['rough']} → {after['rough']}."
          + (f" {len(unscored)} song{'s' if len(unscored) != 1 else ''} without audio data went to the end."
             if unscored else ""), "smooth ok")  # "smooth": shown next to the button, not at the top
    return redirect(url_for("playlist", playlist_id=playlist_id, _anchor="songs"))


@app.route("/playlists/<int:playlist_id>/delete", methods=["POST"])
@login_required
def delete_playlist(playlist_id):
    pl = playlist_or_404(playlist_id)
    if pl["owner_id"] != session["user_id"]:
        abort(403)
    execute("DELETE FROM playlists WHERE playlist_id = %s", (playlist_id,))
    flash(f"Deleted playlist '{pl['name']}'.", "ok")
    return redirect(url_for("home"))  # (from the playlist's own page too: it no longer exists)


@app.route("/playlists/<int:playlist_id>/tracks", methods=["POST"])
@login_required
def add_track(playlist_id):
    playlist_or_404(playlist_id)
    try:
        execute("INSERT INTO playlist_tracks (playlist_id, track_id, added_by) VALUES (%s, %s, %s)",
                (playlist_id, request.form["track_id"], session["user_id"]))
        flash("Added to playlist.", "ok")
    except pymysql.err.IntegrityError:
        get_db().rollback()
        flash("That song is already in the playlist.", "error")
    return redirect(request.referrer or url_for("playlist", playlist_id=playlist_id))


@app.route("/playlists/<int:playlist_id>/tracks/<track_id>/delete", methods=["POST"])
@login_required
def remove_track(playlist_id, track_id):
    playlist_or_404(playlist_id)
    execute("DELETE FROM playlist_tracks WHERE playlist_id = %s AND track_id = %s", (playlist_id, track_id))
    flash("Removed from playlist.", "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


# ---------------------------------------------------------------- swipe feed: vibe ranking + refinement
@app.route("/playlists/<int:playlist_id>/swipe", methods=["GET", "POST"])
@login_required
def swipe(playlist_id):
    pl = ensure_target(playlist_or_404(playlist_id))
    uid = session["user_id"]
    if request.method == "POST":
        track_id = request.form["track_id"]
        liked = request.form.get("liked") == "1"
        if request.form.get("exploration", "").isdigit():  # the slider's latest value rides along with each swipe
            execute("UPDATE users SET exploration = %s WHERE user_id = %s",
                    (min(100, int(request.form["exploration"])) / 100, uid))
        execute("INSERT INTO swipes (user_id, playlist_id, track_id, liked) VALUES (%s, %s, %s, %s)",
                (uid, playlist_id, track_id, liked))
        if liked:
            execute("INSERT IGNORE INTO playlist_tracks (playlist_id, track_id, added_by) VALUES (%s, %s, %s)",
                    (playlist_id, track_id, uid))
        for sql, params in vibes.refine_sql(playlist_id, track_id, liked):
            execute(sql, params)
        return redirect(url_for("swipe", playlist_id=playlist_id))

    # exploration: how often the next card comes from a much wider pool of near-matches
    exploration = float(query("SELECT exploration FROM users WHERE user_id = %s", (uid,), one=True)["exploration"])
    exploring = random.random() < exploration
    track = recommend(pl, pool=300 if exploring else 20)
    counts = query("""
        SELECT COALESCE(SUM(liked), 0) AS rights, COALESCE(SUM(NOT liked), 0) AS lefts FROM swipes
        WHERE user_id = %s AND playlist_id = %s""", (uid, playlist_id), one=True)
    return render_template("swipe.html", pl=pl, track=track, counts=counts,
                           exploring=exploring, exploration=exploration, spotify_linked=spotify_link() is not None)


@app.route("/playlists/<int:playlist_id>/finish")
@login_required
def finish_swiping(playlist_id):
    pl = playlist_or_404(playlist_id)
    flash(f"Saved your picks to '{pl['name']}'.", "ok")
    return redirect(url_for("home"))


@app.route("/settings/exploration", methods=["POST"])
@login_required
def set_exploration():
    """Saved as soon as the slider moves (the swipe page posts here in the background), so it sticks between swipes."""
    try:
        value = min(1.0, max(0.0, float(request.form.get("exploration", 30)) / 100))
    except ValueError:
        abort(400)
    execute("UPDATE users SET exploration = %s WHERE user_id = %s", (value, session["user_id"]))
    if request.headers.get("X-Requested-With") == "fetch":
        return "", 204
    return redirect(request.referrer or url_for("home"))


# ---------------------------------------------------------------- Spotify: link accounts, import, export, play
IMPORT_MAX = 1000     # songs read from one Spotify playlist
SPOTIFY_ID_RE = re.compile(r"^[0-9A-Za-z]{22}$")


class SpotifyNotLinked(Exception):
    pass


def spotify_link():
    """The current user's linked Spotify account row, or None."""
    return query("SELECT * FROM spotify_accounts WHERE user_id = %s", (session["user_id"],), one=True)


def spotify_token():
    """A working access token for the current user, refreshed if it has expired."""
    acct = spotify_link()
    if acct is None:
        raise SpotifyNotLinked()
    if acct["expires_at"] > datetime.now():
        return acct["access_token"]
    try:
        tokens = spotify.refresh(acct["refresh_token"])
    except spotify.SpotifyError as e:
        if e.status in (400, 401):  # refresh token revoked or expired: the link is gone
            execute("DELETE FROM spotify_accounts WHERE user_id = %s", (session["user_id"],))
            raise SpotifyNotLinked()
        raise
    execute("UPDATE spotify_accounts SET access_token = %s, refresh_token = %s, expires_at = %s WHERE user_id = %s",
            (tokens["access_token"], tokens["refresh_token"], datetime.fromtimestamp(tokens["expires_at"]),
             session["user_id"]))
    return tokens["access_token"]


def spotify_problem(e):
    """A friendly sentence for a Spotify failure."""
    if isinstance(e, SpotifyNotLinked):
        return "Link your Spotify account first (Spotify page)."
    msg = str(e)
    if e.status == 401:
        return "Your Spotify login expired. Unlink and link your Spotify account again."
    if e.status == 403 and ("premium" in msg.lower() or e.reason == "PREMIUM_REQUIRED"):
        return "Playing full songs needs Spotify Premium."
    if e.status == 403:
        return (f"Spotify said no ({msg}). The app is in Spotify's Personal tier: every user has to be added "
                "under User Management in the app's Spotify dashboard.")
    if e.status == 429:
        return "Spotify is rate-limiting the app. Try again in a minute."
    return f"Spotify error: {msg}"


@app.route("/spotify")
@login_required
def spotify_page():
    acct, playlists, problem = spotify_link(), [], None
    if acct:
        try:
            playlists = spotify.paged(spotify_token(), "/me/playlists", {"limit": 50}, 200)
            for p in playlists:
                p["total"] = spotify.playlist_total(p)
                p["image"] = (p.get("images") or [{}])[0].get("url") if p.get("images") else None
        except (spotify.SpotifyError, SpotifyNotLinked) as e:
            problem = spotify_problem(e)
            acct = spotify_link()
    return render_template("spotify.html", acct=acct, playlists=playlists, problem=problem,
                           configured=spotify.configured())


@app.route("/spotify/link")
@login_required
def spotify_link_start():
    if not spotify.configured():
        flash("Spotify isn't set up yet: put the app's Client ID in config.py (see README).", "error")
        return redirect(url_for("spotify_page"))
    state, verifier, url = spotify.new_login()
    session["spotify_state"], session["spotify_verifier"] = state, verifier
    return redirect(url)


@app.route("/spotify/callback")
@login_required
def spotify_callback():
    state, verifier = session.pop("spotify_state", None), session.pop("spotify_verifier", None)
    if request.args.get("error"):
        flash(f"Spotify linking cancelled ({request.args['error']}).", "error")
        return redirect(url_for("spotify_page"))
    if not state or request.args.get("state") != state or not request.args.get("code"):
        flash("That Spotify login didn't match this session. Try linking again.", "error")
        return redirect(url_for("spotify_page"))
    try:
        tokens = spotify.exchange_code(request.args["code"], verifier)
        me = spotify.call(tokens["access_token"], "GET", "/me")
    except spotify.SpotifyError as e:
        flash(spotify_problem(e), "error")
        return redirect(url_for("spotify_page"))
    account_id = me.get("account_id") or me["id"]  # Spotify asks apps to link on account_id since May 2026
    taken = query("SELECT user_id FROM spotify_accounts WHERE spotify_account_id = %s AND user_id <> %s",
                  (account_id, session["user_id"]), one=True)
    if taken:
        flash("That Spotify account is already linked to another Wavelength account.", "error")
        return redirect(url_for("spotify_page"))
    execute("""INSERT INTO spotify_accounts (user_id, spotify_account_id, display_name, access_token, refresh_token,
                                             expires_at, scopes) VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE spotify_account_id = VALUES(spotify_account_id),
                   display_name = VALUES(display_name), access_token = VALUES(access_token),
                   refresh_token = VALUES(refresh_token), expires_at = VALUES(expires_at), scopes = VALUES(scopes)""",
            (session["user_id"], account_id, (me.get("display_name") or me.get("id") or "")[:255],
             tokens["access_token"], tokens.get("refresh_token"), datetime.fromtimestamp(tokens["expires_at"]),
             tokens.get("scope", "")[:512]))
    flash(f"Linked Spotify account {me.get('display_name') or me.get('id')}.", "ok")
    return redirect(url_for("spotify_page"))


@app.route("/spotify/unlink", methods=["POST"])
@login_required
def spotify_unlink():
    execute("DELETE FROM spotify_accounts WHERE user_id = %s", (session["user_id"],))
    flash("Unlinked your Spotify account.", "ok")
    return redirect(url_for("spotify_page"))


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
                ORDER BY t.name = x.name DESC, t.popularity DESC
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
            execute("INSERT INTO artists (artist_id, name) VALUES " + ", ".join(["(%s, %s)"] * len(new)),
                    [x for n in new for x in (artist_ids[n], n[:512])])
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
    def year(t):
        y = ((t.get("album") or {}).get("release_date") or "")[:4]
        return int(y) if y.isdigit() and 1900 <= int(y) <= 2100 else None

    execute("INSERT IGNORE INTO tracks (track_id, name, album_id, popularity, duration_ms, explicit, release_year, "
            "source) VALUES " + ", ".join(["(%s, %s, %s, %s, %s, %s, %s, 'spotify')"] * len(objs)),
            [x for t in objs for x in (
                t["id"], (t.get("name") or "?")[:512],
                album_ids.get(((t.get("album") or {}).get("name"),
                               artist_ids.get(((t.get("artists") or [{}])[0] or {}).get("name")))),
                t.get("popularity"), t.get("duration_ms"), bool(t.get("explicit")), year(t))])
    pairs = list(dict.fromkeys((t["id"], artist_ids[a["name"]]) for t in objs
                               for a in (t.get("artists") or []) if a.get("name") in artist_ids))
    if pairs:
        execute("INSERT IGNORE INTO track_artists (track_id, artist_id) VALUES " + ", ".join(["(%s, %s)"] * len(pairs)),
                [x for pair in pairs for x in pair])


@app.route("/spotify/import/<spotify_id>", methods=["POST"])
@login_required
def spotify_import(spotify_id):
    """Copy a Spotify playlist into Wavelength: its songs that are in our catalog, in order, and a vibe
    (target + genre weights) learned from them, so swiping continues in the same style."""
    if not SPOTIFY_ID_RE.match(spotify_id):
        abort(404)
    try:
        token = spotify_token()
        info = spotify.call(token, "GET", f"/playlists/{spotify_id}")
        entries = spotify.paged(token, f"/playlists/{spotify_id}/items", {"limit": 100}, IMPORT_MAX)
    except (spotify.SpotifyError, SpotifyNotLinked) as e:
        flash(spotify_problem(e), "error")
        return redirect(url_for("spotify_page"))
    objs = [t for t in map(spotify.track_of, entries) if t and SPOTIFY_ID_RE.match(t["id"])]
    if not objs:
        flash(f"'{info.get('name')}' has no songs to import.", "error")
        return redirect(url_for("spotify_page"))
    songs = [(i, t["id"], t.get("name") or "", ((t.get("artists") or [{}])[0] or {}).get("name") or "")
             for i, t in enumerate(objs)]
    found = match_catalog(songs)
    missing = [t for i, t in enumerate(objs) if i not in found]
    add_spotify_tracks(list({t["id"]: t for t in missing}.values()))
    for i, t in enumerate(objs):
        found.setdefault(i, (t["id"], "no data"))
    order = list(dict.fromkeys(found[i][0] for i in sorted(found)))  # keep Spotify's order, drop repeats

    name = (info.get("name") or "Spotify playlist")[:100]
    playlist_id = execute("""INSERT INTO playlists (owner_id, name, description, vibe_matches, spotify_source_id)
                             VALUES (%s, %s, %s, %s, %s)""",
                          (session["user_id"], name, "Imported from Spotify",
                           "learned from the imported songs", spotify_id))
    execute("INSERT INTO playlist_tracks (playlist_id, track_id, added_by, position) VALUES "
            + ", ".join(["(%s, %s, %s, %s)"] * len(order)),
            [x for i, tid in enumerate(order) for x in (playlist_id, tid, session["user_id"], i)])
    # the vibe: the average sound of the imported songs ...
    cols = ", ".join(f"AVG(t.{f}) AS {f}" for f in vibes.FEATURES)
    sets = ", ".join(f"p.target_{f} = a.{f}" for f in vibes.FEATURES)
    execute(f"""UPDATE playlists p
                JOIN (SELECT {cols} FROM playlist_tracks pt JOIN tracks t ON t.track_id = pt.track_id
                      WHERE pt.playlist_id = %s AND t.tempo > 0) a
                SET {sets} WHERE p.playlist_id = %s""", (playlist_id, playlist_id))
    # ... and their genres, weighted by how many of those songs have each (30% of them = full weight)
    with_data = len({found[i][0] for i in found if found[i][1] != "no data"})
    if with_data:
        execute("""INSERT INTO playlist_genres (playlist_id, genre_id, weight)
                   SELECT pt.playlist_id, tg.genre_id, LEAST(1.0, COUNT(*) / (0.3 * %s))
                   FROM playlist_tracks pt JOIN track_genres tg ON tg.track_id = pt.track_id
                   WHERE pt.playlist_id = %s
                   GROUP BY pt.playlist_id, tg.genre_id
                   HAVING COUNT(*) >= GREATEST(2, 0.1 * %s)""", (with_data, playlist_id, with_data))
    how = [found[i][1] for i in found]
    no_data, repeats = how.count("no data"), len(found) - len(order)
    msg = (f"Imported '{name}' with all {len(order)} songs. {len(found) - no_data} have Wavelength audio data "
           f"({how.count('exact')} exact, {how.count('title')} matched by title and artist) and set the vibe, "
           "so swiping adds more like them.")
    if no_data:
        msg += (f" {no_data} {'isn' if no_data == 1 else 'aren'}'t in the dataset: "
                f"{'it is' if no_data == 1 else 'they are'} in the playlist and save{'s' if no_data == 1 else ''} "
                "to Spotify, but without audio data it doesn't shape the vibe.")
    if repeats:
        msg += f" {repeats} repeat{'s' if repeats != 1 else ''} dropped."
    flash(msg, "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


# @app.route("/playlists/<int:playlist_id>/spotify/export", methods=["POST"])
# @login_required
# def spotify_export(playlist_id):
#     """Save the playlist to the user's Spotify, in its (smoothed) order. Exporting again adds songs that
#     are new since last time to the same Spotify playlist."""
#     pl = playlist_or_404(playlist_id)
#     ids = [r["track_id"] for r in query("""
#         SELECT track_id FROM playlist_tracks WHERE playlist_id = %s
#         ORDER BY position IS NULL, position, added_at DESC""", (playlist_id,))]
#     if not ids:
#         flash("The playlist is empty.", "error")
#         return redirect(url_for("playlist", playlist_id=playlist_id))
#     try:
#         token = spotify_token()
#         prev = query("SELECT spotify_playlist_id FROM playlist_exports WHERE playlist_id = %s AND user_id = %s",
#                      (playlist_id, session["user_id"]), one=True)
#         sp_id, already = prev and prev["spotify_playlist_id"], set()
#         if sp_id:
#             try:
#                 already = {t["id"] for t in map(spotify.track_of, spotify.paged(
#                     token, f"/playlists/{sp_id}/items", {"limit": 100}, 10000)) if t}
#             except spotify.SpotifyError as e:
#                 if e.status not in (403, 404):
#                     raise
#                 sp_id = None  # deleted (or no longer ours) on Spotify: make a new one
#         if not sp_id:
#             about = f"Made with Wavelength. Vibe: {pl['vibe_prompt']}" if pl["vibe_prompt"] else "Made with Wavelength"
#             sp_id = spotify.call(token, "POST", "/me/playlists",
#                                  body={"name": pl["name"], "description": about[:300], "public": False})["id"]
#             execute("""INSERT INTO playlist_exports (playlist_id, user_id, spotify_playlist_id) VALUES (%s, %s, %s)
#                        ON DUPLICATE KEY UPDATE spotify_playlist_id = VALUES(spotify_playlist_id),
#                                                exported_at = CURRENT_TIMESTAMP""",
#                     (playlist_id, session["user_id"], sp_id))
#         new = [tid for tid in ids if tid not in already]
#         for i in range(0, len(new), 100):
#             spotify.call(token, "POST", f"/playlists/{sp_id}/items",
#                          body={"uris": [f"spotify:track:{tid}" for tid in new[i:i + 100]]})
#     except (spotify.SpotifyError, SpotifyNotLinked) as e:
#         flash(spotify_problem(e), "error")
#         return redirect(url_for("playlist", playlist_id=playlist_id))
#     flash(f"Saved to Spotify: {len(new)} song{'s' if len(new) != 1 else ''} added"
#           + (f" ({len(already)} were already there)." if already else "."), "ok")
#     return redirect(url_for("playlist", playlist_id=playlist_id))


@app.route("/playlists/<int:playlist_id>/spotify/export", methods=["POST"])
@login_required
def spotify_export(playlist_id):
    """Sync the playlist to the user's Spotify: same songs, same (smoothed) order. Songs that are on the
    Spotify playlist but not in Wavelength are kept, moved to the end, so nothing is deleted over there."""
    pl = playlist_or_404(playlist_id)
    ids = [r["track_id"] for r in query("""
        SELECT track_id FROM playlist_tracks WHERE playlist_id = %s
        ORDER BY position IS NULL, position, added_at DESC""", (playlist_id,))]
    if not ids:
        flash("The playlist is empty.", "error")
        return redirect(url_for("playlist", playlist_id=playlist_id))
    try:
        token = spotify_token()
        prev = query("SELECT spotify_playlist_id FROM playlist_exports WHERE playlist_id = %s AND user_id = %s",
                     (playlist_id, session["user_id"]), one=True)
        sp_id, current = prev and prev["spotify_playlist_id"], []   # current: Spotify's songs, in order
        if sp_id:
            try:
                current = [t["id"] for t in map(spotify.track_of, spotify.paged(
                    token, f"/playlists/{sp_id}/items", {"limit": 100}, 10000)) if t]
            except spotify.SpotifyError as e:
                if e.status not in (403, 404):
                    raise
                sp_id, current = None, []  # deleted (or no longer ours) on Spotify: make a new one
        if not sp_id:
            about = f"Made with Wavelength. Vibe: {pl['vibe_prompt']}" if pl["vibe_prompt"] else "Made with Wavelength"
            sp_id = spotify.call(token, "POST", "/me/playlists",
                                 body={"name": pl["name"], "description": about[:300], "public": False})["id"]
            execute("""INSERT INTO playlist_exports (playlist_id, user_id, spotify_playlist_id) VALUES (%s, %s, %s)
                       ON DUPLICATE KEY UPDATE spotify_playlist_id = VALUES(spotify_playlist_id),
                                               exported_at = CURRENT_TIMESTAMP""",
                    (playlist_id, session["user_id"], sp_id))

        ours = set(ids)
        extras = [tid for tid in dict.fromkeys(current) if tid not in ours]  # only on Spotify: keep, at the end
        desired = ids + extras
        added = len(ours - set(current))
        reordered = bool(current) and [t for t in current if t in ours] != [t for t in ids if t in set(current)]

        if desired == current:
            flash("Spotify is already up to date.", "ok")
            return redirect(url_for("playlist", playlist_id=playlist_id))

        # PUT replaces the whole playlist with the first 100 (this is what fixes the order);
        # POST appends the rest, 100 at a time (Spotify's limit per request)
        uris = [f"spotify:track:{tid}" for tid in desired]
        spotify.call(token, "PUT", f"/playlists/{sp_id}/items", body={"uris": uris[:100]})
        for i in range(100, len(uris), 100):
            spotify.call(token, "POST", f"/playlists/{sp_id}/items", body={"uris": uris[i:i + 100]})
        execute("UPDATE playlist_exports SET exported_at = CURRENT_TIMESTAMP "
                "WHERE playlist_id = %s AND user_id = %s", (playlist_id, session["user_id"]))
    except (spotify.SpotifyError, SpotifyNotLinked) as e:
        flash(spotify_problem(e), "error")
        return redirect(url_for("playlist", playlist_id=playlist_id))

    parts = []
    if added:
        parts.append(f"{added} song{'s' if added != 1 else ''} added")
    if reordered:
        parts.append("order updated")
    if extras:
        parts.append(f"{len(extras)} song{'s' if len(extras) != 1 else ''} only on Spotify kept at the end")
    flash("Synced to Spotify: " + (", ".join(parts) or "order updated") + ".", "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


@app.route("/spotify/play", methods=["POST"])
@login_required
def spotify_play():
    """Play a whole song on the user's own Spotify (phone, desktop app or web player). Needs Premium."""
    track_id = request.form.get("track_id", "")
    if not SPOTIFY_ID_RE.match(track_id):
        abort(400)
    body = {"uris": [f"spotify:track:{track_id}"]}
    try:
        token = spotify_token()
        try:
            spotify.call(token, "PUT", "/me/player/play", body=body)
        except spotify.SpotifyError as e:
            if e.status != 404:  # 404 = no active device: wake the first one Spotify knows about
                raise
            devices = (spotify.call(token, "GET", "/me/player/devices") or {}).get("devices") or []
            if not devices:
                return jsonify(ok=False, message="Open Spotify on your phone or computer, then press play again.")
            spotify.call(token, "PUT", "/me/player/play", {"device_id": devices[0]["id"]}, body)
    except (spotify.SpotifyError, SpotifyNotLinked) as e:
        return jsonify(ok=False, message=spotify_problem(e))
    return jsonify(ok=True, message="Playing on your Spotify.")


YEAR_LOOKUPS = 25  # Spotify lookups per request (one per album); the page asks again until it's done


@app.route("/years", methods=["POST"])
@login_required
def lookup_years():
    """Release years for the given tracks, filling in missing ones from Spotify with the user's linked account.
    Every track on an album shares its release year, so it looks up one track per album and saves the year
    for the whole album (later pages and the era filter get it too)."""
    ids = [i for i in ((request.get_json(silent=True) or {}).get("ids") or [])[:300]
           if isinstance(i, str) and SPOTIFY_ID_RE.match(i)]
    if not ids:
        return jsonify(years={}, remaining=0, looked_up=0, linked=True)
    marks = ", ".join(["%s"] * len(ids))
    rows = query(f"SELECT track_id, album_id, release_year FROM tracks WHERE track_id IN ({marks})", ids)
    years = {r["track_id"]: r["release_year"] for r in rows if r["release_year"]}
    todo = {}  # one track per album (tracks without an album are looked up on their own)
    for r in rows:
        if not r["release_year"]:
            key = r["album_id"] if r["album_id"] is not None else ("track", r["track_id"])
            todo.setdefault(key, []).append(r["track_id"])
    looked_up, linked, problem = 0, True, None
    if todo:
        try:
            token = spotify_token()
            for album, tracks in list(todo.items())[:YEAR_LOOKUPS]:
                try:
                    found = spotify.call(token, "GET", f"/tracks/{tracks[0]}")
                except spotify.SpotifyError as e:
                    if e.status not in (400, 404):  # rate limit, permissions, outage: stop and say why
                        problem = spotify_problem(e)
                        app.logger.warning("release-year lookup failed: %s %s", e.status, e)
                        break
                    found = None  # Spotify doesn't know this track: skip it
                looked_up += 1
                del todo[album]
                y = (((found or {}).get("album") or {}).get("release_date") or "")[:4]
                if not y.isdigit():
                    continue
                if isinstance(album, tuple):
                    execute("UPDATE tracks SET release_year = %s WHERE track_id = %s", (int(y), tracks[0]))
                else:
                    execute("UPDATE tracks SET release_year = %s WHERE album_id = %s AND release_year IS NULL",
                            (int(y), album))
                years.update({t: int(y) for t in tracks})
        except SpotifyNotLinked:
            linked = False
    return jsonify(years=years, remaining=len(todo), looked_up=looked_up, linked=linked, problem=problem)


# ---------------------------------------------------------------- profile: a Wrapped-style summary
# "Your songs": everything a user added to a playlist, swiped right on, or played
MY_SONGS = """SELECT track_id FROM playlist_tracks WHERE added_by = %s
              UNION SELECT track_id FROM swipes WHERE user_id = %s AND liked
              UNION SELECT track_id FROM listening_history WHERE user_id = %s"""
SOUND_WORDS = {  # feature -> (more, less)
    "energy": ("more energetic", "calmer"), "valence": ("happier", "moodier"),
    "danceability": ("more danceable", "less danceable"), "acousticness": ("more acoustic", "more electronic"),
    "instrumentalness": ("more instrumental", "more vocal"), "tempo": ("faster", "slower"),
}
SOUND_LABELS = {"energy": "Energy", "valence": "Mood", "danceability": "Dance", "acousticness": "Acoustic",
                "instrumentalness": "Instrumental", "tempo": "Tempo"}


def are_friends(a, b):
    return query("""SELECT 1 AS x FROM friendships WHERE status = 'accepted'
                    AND ((user_id = %s AND friend_id = %s) OR (user_id = %s AND friend_id = %s))""",
                 (a, b, b, a), one=True) is not None


def time_of_day(hour):
    return ("a night owl" if hour < 5 or hour >= 22 else "an early bird" if hour < 9
            else "a daytime listener" if hour < 17 else "an evening listener")


def personality(energy_pct, mood_pct):
    """Two-word label from where the user's music sits on energy and mood (percentiles vs the catalog)."""
    if energy_pct >= 50:
        return ("Bright & Bold", "high-energy and upbeat") if mood_pct >= 50 else ("Dark & Driven", "intense and moody")
    return ("Sunny & Laid-back", "relaxed and cheerful") if mood_pct >= 50 else ("Moody & Mellow", "soft and reflective")


def profile_data(uid):
    """Everything on the profile page, from about ten aggregate queries over the user's songs and activity."""
    mine = (uid, uid, uid)
    d = {"counts": query("""
        SELECT (SELECT COUNT(*) FROM swipes WHERE user_id = %s) AS swipes,
               (SELECT COALESCE(SUM(liked), 0) FROM swipes WHERE user_id = %s) AS likes,
               (SELECT COUNT(*) FROM playlists WHERE owner_id = %s) AS playlists,
               (SELECT COUNT(*) FROM playlist_tracks WHERE added_by = %s) AS saved,
               (SELECT COUNT(*) FROM listening_history WHERE user_id = %s) AS plays,
               (SELECT COALESCE(SUM(ms_played), 0) DIV 60000 FROM listening_history WHERE user_id = %s) AS minutes,
               (SELECT COUNT(*) FROM friendships WHERE status = 'accepted' AND (user_id = %s OR friend_id = %s))
                   AS friends""", (uid,) * 8, one=True)}

    # your sound: the average of your songs, and where that sits in the catalog (percentile per feature)
    cols = ", ".join(f"AVG(t.{f}) AS {f}" for f in vibes.FEATURES)
    sound = query(f"""SELECT COUNT(*) AS n, {cols} FROM ({MY_SONGS}) m JOIN tracks t ON t.track_id = m.track_id
                      WHERE t.tempo > 0""", mine, one=True)
    d["n_songs"] = sound["n"]
    if sound["n"]:
        avg = {f: float(sound[f]) for f in vibes.FEATURES}
        below = ", ".join(f"AVG({f} < %s) AS {f}" for f in vibes.FEATURES)
        pct = query(f"SELECT {below} FROM tracks WHERE tempo > 0", [avg[f] for f in vibes.FEATURES], one=True)
        pct = {f: round(100 * float(pct[f])) for f in vibes.FEATURES}
        stats = catalog_stats()
        d["sound"] = [{"label": SOUND_LABELS[f], "value": avg[f], "pct": pct[f],
                       "catalog": stats[f][0], "lo": vibes.BOUNDS[f][0], "hi": vibes.BOUNDS[f][1]}
                      for f in vibes.FEATURES]
        # the headline fact: the feature where you're furthest from the middle of the catalog
        f = max(vibes.FEATURES, key=lambda f: abs(pct[f] - 50))
        more, less = SOUND_WORDS[f]
        # (the page adds "Your music is" / "JJ's music is")
        d["headline"] = f"{more} than {pct[f]}%" if pct[f] >= 50 else f"{less} than {100 - pct[f]}%"
        d["personality"] = personality(pct["energy"], pct["valence"])
        # your vibe: the reference vibe (vibes.ANCHORS) closest to your average sound
        z = lambda f, v: (v - stats[f][0]) / stats[f][1]
        name, *_ = min(vibes.ANCHORS, key=lambda a: sum(w * (z(f, avg[f]) - z(f, a[2][f])) ** 2
                                                         for f, w in vibes.FEATURES.items()))
        d["vibe"] = name

    d["top_genres"] = query(f"""
        SELECT g.name, COUNT(*) AS n FROM ({MY_SONGS}) m
        JOIN track_genres tg ON tg.track_id = m.track_id JOIN genres g ON g.genre_id = tg.genre_id
        GROUP BY g.genre_id ORDER BY n DESC, g.name LIMIT 5""", mine)
    d["genre_count"] = query(f"""
        SELECT COUNT(DISTINCT tg.genre_id) AS n, (SELECT COUNT(*) FROM genres) AS total
        FROM ({MY_SONGS}) m JOIN track_genres tg ON tg.track_id = m.track_id""", mine, one=True)
    d["top_artists"] = query(f"""
        SELECT a.name, COUNT(*) AS n FROM ({MY_SONGS}) m
        JOIN track_artists ta ON ta.track_id = m.track_id JOIN artists a ON a.artist_id = ta.artist_id
        GROUP BY a.artist_id ORDER BY n DESC, a.name LIMIT 5""", mine)
    d["decade"] = query(f"""
        SELECT FLOOR(t.release_year / 10) * 10 AS decade, COUNT(*) AS n FROM ({MY_SONGS}) m
        JOIN tracks t ON t.track_id = m.track_id WHERE t.release_year IS NOT NULL
        GROUP BY decade ORDER BY n DESC LIMIT 1""", mine, one=True)

    d["top_song"] = query(f"""
        SELECT t.name, {ARTISTS_OF} AS artists, COUNT(*) AS plays, SUM(lh.ms_played) DIV 60000 AS minutes
        FROM listening_history lh JOIN tracks t ON t.track_id = lh.track_id
        WHERE lh.user_id = %s GROUP BY t.track_id ORDER BY minutes DESC, plays DESC LIMIT 1""", (uid,), one=True)
    hour = query("""SELECT HOUR(played_at) AS h, COUNT(*) AS n FROM listening_history WHERE user_id = %s
                    GROUP BY h ORDER BY n DESC LIMIT 1""", (uid,), one=True)
    d["listener"] = time_of_day(hour["h"]) if hour else None
    d["latest_like"] = query(f"""
        SELECT t.name, {ARTISTS_OF} AS artists FROM swipes s JOIN tracks t ON t.track_id = s.track_id
        WHERE s.user_id = %s AND s.liked ORDER BY s.swiped_at DESC, s.swipe_id DESC LIMIT 1""", (uid,), one=True)
    d["skipped_genre"] = query("""
        SELECT g.name, SUM(NOT s.liked) AS skips, COUNT(*) AS n FROM swipes s
        JOIN track_genres tg ON tg.track_id = s.track_id JOIN genres g ON g.genre_id = tg.genre_id
        WHERE s.user_id = %s GROUP BY g.genre_id HAVING COUNT(*) >= 3 AND SUM(NOT s.liked) > 0
        ORDER BY SUM(NOT s.liked) / COUNT(*) DESC, skips DESC LIMIT 1""", (uid,), one=True)
    c = d["counts"]
    if c["swipes"]:
        rate = round(100 * int(c["likes"]) / int(c["swipes"]))
        d["swiper"] = (rate, "an easy crowd" if rate >= 70 else "picky" if rate < 35 else "balanced")
    return d


@app.route("/profile")
@login_required
def my_profile():
    return redirect(url_for("profile", username=session["username"]))


@app.route("/u/<username>")
@login_required
def profile(username):
    user = query("SELECT user_id, username, display_name, created_at, exploration FROM users WHERE username = %s",
                 (username,), one=True)
    if user is None:
        abort(404)
    own = user["user_id"] == session["user_id"]
    if not own and not are_friends(user["user_id"], session["user_id"]):
        flash(f"Only @{username}'s friends can see their profile.", "error")
        return redirect(request.referrer or url_for("home"))
    link = query("SELECT display_name FROM spotify_accounts WHERE user_id = %s", (user["user_id"],), one=True)
    match = None if own else taste_match(taste_of(session["user_id"]), taste_of(user["user_id"]))
    return render_template("profile.html", user=user, own=own, spotify=link, match=match,
                           **profile_data(user["user_id"]))


# ---------------------------------------------------------------- shared playlists: collaborators + blends
def friends_of(uid):
    return query("""
        SELECT u.user_id, u.username, u.display_name FROM users u
        WHERE u.user_id IN (
            SELECT friend_id FROM friendships WHERE user_id = %s AND status = 'accepted'
            UNION
            SELECT user_id FROM friendships WHERE friend_id = %s AND status = 'accepted')
        ORDER BY u.username""", (uid, uid))


def taste_of(uid):
    """A user's taste from their songs (see MY_SONGS): average sound and the share of songs in each genre."""
    mine = (uid, uid, uid)
    cols = ", ".join(f"AVG(t.{f}) AS {f}" for f in vibes.FEATURES)
    row = query(f"""SELECT COUNT(*) AS n, {cols} FROM ({MY_SONGS}) m JOIN tracks t ON t.track_id = m.track_id
                    WHERE t.tempo > 0""", mine, one=True)
    shares = {r["genre_id"]: (r["name"], float(r["share"])) for r in query(f"""
        SELECT tg.genre_id, g.name, COUNT(*) / (SELECT COUNT(*) FROM ({MY_SONGS}) x) AS share
        FROM ({MY_SONGS}) m JOIN track_genres tg ON tg.track_id = m.track_id JOIN genres g ON g.genre_id = tg.genre_id
        GROUP BY tg.genre_id, g.name""", mine * 2)}
    sound = {f: float(row[f]) for f in vibes.FEATURES} if row["n"] else None
    return {"sound": sound, "genres": shares}


def taste_match(a, b):
    """0-100: half genre overlap (cosine similarity of genre shares), half how close the two average sounds are
    (weighted distance in std-devs, 0 apart = 100%, 1.5 or more apart = 0%). None if either has no songs."""
    if not a["sound"] or not b["sound"] or not a["genres"] or not b["genres"]:
        return None
    ga, gb = ({g: s for g, (_, s) in t["genres"].items()} for t in (a, b))
    dot = sum(ga[g] * gb.get(g, 0) for g in ga)
    cosine = dot / (math.sqrt(sum(v * v for v in ga.values())) * math.sqrt(sum(v * v for v in gb.values())))
    stats = catalog_stats()
    dist = math.sqrt(sum(w * ((a["sound"][f] - b["sound"][f]) / stats[f][1]) ** 2 for f, w in vibes.FEATURES.items())
                     / sum(vibes.FEATURES.values()))
    return round(100 * (0.5 * cosine + 0.5 * max(0.0, 1 - dist / 1.5)))


def start_blend(playlist_id, friend, use_target=True):
    """Share a new playlist with a friend and start its vibe from both people's taste:
    - target: the midpoint of the two average sounds (each person counts equally, however many songs they have);
    - genres: sqrt(share_a * share_b) (big only when *both* like a genre) plus a little of the plain average,
      scaled so the top genre has weight 1.
    Returns a sentence for the flash message."""
    me = session["user_id"]
    execute("INSERT IGNORE INTO playlist_collaborators (playlist_id, user_id) VALUES (%s, %s)",
            (playlist_id, friend["user_id"]))
    a, b = taste_of(me), taste_of(friend["user_id"])
    match = taste_match(a, b)
    names = {g: n for t in (a, b) for g, (n, _) in t["genres"].items()}
    sa, sb = ({g: s for g, (_, s) in t["genres"].items()} for t in (a, b))
    raw = {g: math.sqrt(sa.get(g, 0) * sb.get(g, 0)) + 0.25 * (sa.get(g, 0) + sb.get(g, 0)) / 2 for g in names}
    top = max(raw.values(), default=0)
    weights = {g: round(w / top, 3) for g, w in sorted(raw.items(), key=lambda kv: -kv[1])[:8] if top and w / top >= 0.15}
    both = [names[g] for g, _ in sorted(((g, sa[g] * sb[g]) for g in sa if g in sb), key=lambda kv: -kv[1])[:3]]

    sounds = [t["sound"] for t in (a, b) if t["sound"]]
    if use_target and sounds:
        set_target(playlist_id, {f: sum(snd[f] for snd in sounds) / len(sounds) for f in vibes.FEATURES})
        if weights:
            execute("INSERT INTO playlist_genres (playlist_id, genre_id, weight) VALUES "
                    + ", ".join(["(%s, %s, %s)"] * len(weights)),
                    [x for g, w in weights.items() for x in (playlist_id, g, w)])
    about = f"Blend of @{session['username']} + @{friend['username']}"
    if match is not None:
        about += f" · {match}% taste match"
    execute("UPDATE playlists SET description = %s WHERE playlist_id = %s", (about[:255], playlist_id))
    msg = f"Blended with @{friend['username']}"
    msg += f" ({match}% taste match)" if match is not None else ""
    if not use_target:
        return msg + ". Your vibe description sets the sound; you both can swipe to shape it."
    if not sounds:
        return msg + ". Neither of you has saved songs yet, so it starts from the average sound."
    return msg + (f": you both like {', '.join(both)}." if both else ": a mix of both your sounds.")


@app.route("/playlists/<int:playlist_id>/collaborators", methods=["POST"])
@login_required
def add_collaborator(playlist_id):
    pl = playlist_or_404(playlist_id)
    if pl["owner_id"] != session["user_id"]:
        abort(403)
    friend = query("SELECT user_id, username FROM users WHERE user_id = %s",
                   (request.form.get("user_id", type=int),), one=True)
    if friend is None or not are_friends(friend["user_id"], session["user_id"]):
        flash("You can only add friends to a playlist.", "error")
    else:
        execute("INSERT IGNORE INTO playlist_collaborators (playlist_id, user_id) VALUES (%s, %s)",
                (playlist_id, friend["user_id"]))
        flash(f"@{friend['username']} can now swipe, add and remove songs on '{pl['name']}'.", "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


@app.route("/playlists/<int:playlist_id>/collaborators/<int:user_id>/remove", methods=["POST"])
@login_required
def remove_collaborator(playlist_id, user_id):
    """The owner can remove anyone; a collaborator can remove themself (leave)."""
    pl = playlist_or_404(playlist_id)
    leaving = user_id == session["user_id"]
    if pl["owner_id"] != session["user_id"] and not leaving:
        abort(403)
    execute("DELETE FROM playlist_collaborators WHERE playlist_id = %s AND user_id = %s", (playlist_id, user_id))
    if leaving:
        flash(f"You left '{pl['name']}'.", "ok")
        return redirect(url_for("home"))
    flash("Removed from the playlist.", "ok")
    return redirect(url_for("playlist", playlist_id=playlist_id))


# ---------------------------------------------------------------- search (SELECT ... list results)
@app.route("/search")
@login_required
def search():
    kind = request.args.get("type", "tracks")
    q = request.args.get("q", "").strip()
    genre = request.args.get("genre", "")
    like = f"%{q}%"
    results = []
    uid = session["user_id"]

    if kind == "tracks" and (q or genre):
        results = query(f"""
            SELECT t.track_id, t.name, al.name AS album, t.popularity, t.duration_ms,
                   {ARTISTS_OF} AS artists, {GENRES_OF} AS genres
            FROM tracks t
            LEFT JOIN albums al ON al.album_id = t.album_id
            WHERE (t.name LIKE %s OR t.track_id IN (
                      SELECT ta2.track_id FROM track_artists ta2
                      JOIN artists a2 ON a2.artist_id = ta2.artist_id WHERE a2.name LIKE %s))
              AND (%s = '' OR t.track_id IN (
                      SELECT tg2.track_id FROM track_genres tg2
                      JOIN genres g2 ON g2.genre_id = tg2.genre_id WHERE g2.name = %s))
            ORDER BY t.popularity DESC LIMIT 50""", (like, like, genre, genre))
    elif kind == "users" and q:
        results = query("""
            SELECT u.user_id, u.username, u.display_name, u.created_at,
                   (SELECT COUNT(*) FROM playlists p WHERE p.owner_id = u.user_id) AS n_playlists,
                   (SELECT f.status FROM friendships f
                    WHERE (f.user_id = %s AND f.friend_id = u.user_id)
                       OR (f.friend_id = %s AND f.user_id = u.user_id) LIMIT 1) AS friend_status
            FROM users u
            WHERE (u.username LIKE %s OR u.display_name LIKE %s) AND u.user_id <> %s
            ORDER BY u.username LIMIT 50""", (uid, uid, like, like, uid))
    elif kind == "mine" and q:
        results = query(f"""
            SELECT p.playlist_id, p.name AS playlist, t.track_id, t.name, {ARTISTS_OF} AS artists
            FROM playlists p
            JOIN playlist_tracks pt ON pt.playlist_id = p.playlist_id
            JOIN tracks t ON t.track_id = pt.track_id
            WHERE (p.owner_id = %s OR p.playlist_id IN
                     (SELECT playlist_id FROM playlist_collaborators WHERE user_id = %s))
              AND (p.name LIKE %s OR t.name LIKE %s OR EXISTS (
                      SELECT 1 FROM track_artists ta2 JOIN artists a2 ON a2.artist_id = ta2.artist_id
                      WHERE ta2.track_id = t.track_id AND a2.name LIKE %s))
            ORDER BY p.name, t.name LIMIT 100""", (uid, uid, like, like, like))

    genres = query("SELECT name FROM genres ORDER BY name")
    return render_template("search.html", kind=kind, q=q, genre=genre, results=results,
                           genres=genres, playlists=my_playlists() if kind == "tracks" else [])


# ---------------------------------------------------------------- friends
@app.route("/friends/<int:user_id>/add", methods=["POST"])
@login_required
def add_friend(user_id):
    if user_id == session["user_id"]:
        abort(400)
    try:
        execute("INSERT INTO friendships (user_id, friend_id, status) VALUES (%s, %s, 'pending')",
                (session["user_id"], user_id))
        flash("Friend request sent.", "ok")
    except pymysql.err.IntegrityError:
        get_db().rollback()
        flash("You already sent a request to this user.", "error")
    return redirect(request.referrer or url_for("home"))


@app.route("/friends/<int:user_id>/accept", methods=["POST"])
@login_required
def accept_friend(user_id):
    execute("UPDATE friendships SET status = 'accepted' WHERE user_id = %s AND friend_id = %s",
            (user_id, session["user_id"]))
    flash("Friend request accepted.", "ok")
    return redirect(url_for("home"))


# ---------------------------------------------------------------- database stats (proves "real data")
# @app.route("/stats")
# def stats():
#     tables = [r["name"] for r in query("""
#         SELECT table_name AS name FROM information_schema.tables
#         WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE' ORDER BY table_name""")]
#     counts = [(t, query(f"SELECT COUNT(*) AS n FROM `{t}`", one=True)["n"]) for t in tables]
#     top_genres = query("""
#         SELECT g.name, COUNT(*) AS n FROM track_genres tg JOIN genres g ON g.genre_id = tg.genre_id
#         GROUP BY g.genre_id ORDER BY n DESC LIMIT 10""")
#     return render_template("stats.html", counts=counts, total=sum(n for _, n in counts), top_genres=top_genres)


@app.template_filter("mmss")
def mmss(ms):
    if not ms:
        return ""
    s = int(ms) // 1000
    return f"{s // 60}:{s % 60:02d}"


if __name__ == "__main__":
    # On the course server: HOST=0.0.0.0 PORT=<your port> python3 app.py
    # app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")),
    #         debug=os.environ.get("FLASK_DEBUG", "1" if os.environ.get("HOST") is None else "0") == "1")
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "5043")),
            debug=os.environ.get("FLASK_DEBUG", "1" if os.environ.get("HOST") is None else "0") == "1")
