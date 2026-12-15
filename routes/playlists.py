"""Home, playlist pages (INSERT / UPDATE / DELETE), Fill, Smooth transitions and the swipe feed."""
import random

import pymysql
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from core import flow, vibes
from core.catalog import available_languages, years_loaded
from core.playlists import (add_tracks, apply_vibe, ensure_target, ordered_track_ids, playlist_languages,
                            playlist_or_404, recommend, set_languages, set_target)
from core.spotify_account import spotify_link
from core.sql import ARTISTS_OF, CAN_EDIT, TRACK_ORDER, execute, get_db, query
from core.taste import are_friends, friends_of, profile_data, start_blend
from routes.auth import login_required

bp = Blueprint("playlists", __name__)


@bp.route("/")
@login_required
def home():
    uid = session["user_id"]
    playlists = query(f"""
        SELECT p.playlist_id, p.name, g.name AS genre, COUNT(pt.track_id) AS n_tracks,
               (p.owner_id <> %s) AS shared
        FROM playlists p
        LEFT JOIN genres g ON g.genre_id = p.genre_id
        LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.playlist_id
        WHERE {CAN_EDIT}
        GROUP BY p.playlist_id
        ORDER BY p.created_at DESC, p.playlist_id DESC""", (uid, uid, uid))

    wrapped = profile_data(uid, preview=True)  # preview of the profile page's Wrapped

    friends = friends_of(uid)
    requests_in = query("""
        SELECT u.user_id, u.username, u.display_name FROM friendships f
        JOIN users u ON u.user_id = f.user_id
        WHERE f.friend_id = %s AND f.status = 'pending'""", (uid,))
    genres = query("SELECT genre_id, name FROM genres ORDER BY name")
    return render_template("home.html", playlists=playlists, wrapped=wrapped, friends=friends, requests_in=requests_in,
                           genres=genres, languages=available_languages())


@bp.route("/playlists", methods=["POST"])
@login_required
def create_playlist():
    name = request.form.get("name", "").strip()[:100]
    genre_id = request.form.get("genre_id") or None
    vibe = request.form.get("vibe", "").strip()
    if not name:
        flash("Playlist needs a name.", "error")
        return redirect(url_for("playlists.home"))
    friend = None
    if request.form.get("blend_with", "").isdigit():
        friend = query("SELECT user_id, username FROM users WHERE user_id = %s",
                       (int(request.form["blend_with"]),), one=True)
        if friend is None or not are_friends(friend["user_id"], session["user_id"]):
            flash("You can only blend with a friend.", "error")
            return redirect(url_for("playlists.home"))
    playlist_id = execute("INSERT INTO playlists (owner_id, name, genre_id) VALUES (%s, %s, %s)",
                          (session["user_id"], name, genre_id))
    set_languages(playlist_id, request.form.getlist("languages"))
    msg = f"Created playlist '{name}'."
    if friend:
        msg += " " + start_blend(playlist_id, friend, use_target=not vibe)
    if vibe and not apply_vibe(playlist_id, vibe, genre_id):
        msg += " Couldn't read that vibe, so the feed will use the genre instead."
    flash(msg, "ok")
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


def _form_year(name):
    value = request.form.get(name, "").strip()
    return min(2100, max(1900, int(value))) if value.isdigit() else None


@bp.route("/playlists/<int:playlist_id>/target", methods=["POST"])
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
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/playlists/<int:playlist_id>")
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
        ORDER BY {TRACK_ORDER}""", (playlist_id,))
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
        ORDER BY pg.required DESC, pg.weight DESC, g.name LIMIT 6""", (playlist_id,))
    genres = query("SELECT genre_id, name FROM genres ORDER BY name")
    return render_template("playlist.html", pl=pl, tracks=tracks, collaborators=collaborators, invitable=invitable,
                           genres=genres,
                           top_genres=top_genres, suggestions=recommend(pl, limit=10),
                           languages=available_languages(), chosen_languages=playlist_languages(playlist_id),
                           years_loaded=years_loaded(), flow_summary=flow_summary, rough=flow.ROUGH,
                           spotify_linked=spotify_link() is not None, spotify_export=query(
                               "SELECT spotify_playlist_id FROM playlist_exports WHERE playlist_id = %s AND user_id = %s",
                               (playlist_id, session["user_id"]), one=True))


@bp.route("/playlists/<int:playlist_id>/edit", methods=["POST"])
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
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/playlists/<int:playlist_id>/fill", methods=["POST"])
@login_required
def fill_playlist(playlist_id):
    pl = ensure_target(playlist_or_404(playlist_id))
    picks = recommend(pl, limit=10)
    add_tracks(playlist_id, [t["track_id"] for t in picks])
    flash(f"Added {len(picks)} songs that match the vibe.", "ok")
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/playlists/<int:playlist_id>/smooth", methods=["POST"])
@login_required
def smooth_playlist(playlist_id):
    """Reorder the playlist so each song flows into the next (key, tempo, energy, mood, loudness). See flow.py."""
    playlist_or_404(playlist_id)
    current = ordered_track_ids(playlist_id)
    if len(current) < 3:
        flash("Add at least 3 songs before smoothing.", "smooth error")
        return redirect(url_for("playlists.playlist", playlist_id=playlist_id, _anchor="songs"))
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
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id, _anchor="songs"))


@bp.route("/playlists/<int:playlist_id>/delete", methods=["POST"])
@login_required
def delete_playlist(playlist_id):
    pl = playlist_or_404(playlist_id)
    if pl["owner_id"] != session["user_id"]:
        abort(403)
    execute("DELETE FROM playlists WHERE playlist_id = %s", (playlist_id,))
    flash(f"Deleted playlist '{pl['name']}'.", "ok")
    return redirect(url_for("playlists.home"))  # (from the playlist's own page too: it no longer exists)


@bp.route("/playlists/<int:playlist_id>/tracks", methods=["POST"])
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
    return redirect(request.referrer or url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/playlists/<int:playlist_id>/tracks/<track_id>/delete", methods=["POST"])
@login_required
def remove_track(playlist_id, track_id):
    playlist_or_404(playlist_id)
    execute("DELETE FROM playlist_tracks WHERE playlist_id = %s AND track_id = %s", (playlist_id, track_id))
    flash("Removed from playlist.", "ok")
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/playlists/<int:playlist_id>/swipe", methods=["GET", "POST"])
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
        return redirect(url_for("playlists.swipe", playlist_id=playlist_id))

    # exploration: how often the next card comes from a much wider pool of near-matches
    exploration = float(query("SELECT exploration FROM users WHERE user_id = %s", (uid,), one=True)["exploration"])
    exploring = random.random() < exploration
    track = recommend(pl, pool=300 if exploring else 20)
    counts = query("""
        SELECT COALESCE(SUM(liked), 0) AS rights, COALESCE(SUM(NOT liked), 0) AS lefts FROM swipes
        WHERE user_id = %s AND playlist_id = %s""", (uid, playlist_id), one=True)
    return render_template("swipe.html", pl=pl, track=track, counts=counts,
                           exploring=exploring, exploration=exploration, spotify_linked=spotify_link() is not None)


@bp.route("/settings/exploration", methods=["POST"])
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
    return redirect(request.referrer or url_for("playlists.home"))
