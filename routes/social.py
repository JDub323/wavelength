"""Sharing and finding people: playlist collaborators, search, friend requests."""
import pymysql
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from core.catalog import all_genres
from core.playlists import my_playlists, playlist_or_404
from core.sql import ARTISTS_OF, CAN_EDIT, GENRES_OF, execute, get_db, query
from core.taste import are_friends
from routes.auth import login_required

bp = Blueprint("social", __name__)


@bp.route("/playlists/<int:playlist_id>/collaborators", methods=["POST"])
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
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/playlists/<int:playlist_id>/collaborators/<int:user_id>/remove", methods=["POST"])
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
        return redirect(url_for("playlists.home"))
    flash("Removed from the playlist.", "ok")
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/search")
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
            ORDER BY t.popularity DESC, t.track_id LIMIT 50""", (like, like, genre, genre))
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
            WHERE {CAN_EDIT}
              AND (p.name LIKE %s OR t.name LIKE %s OR EXISTS (
                      SELECT 1 FROM track_artists ta2 JOIN artists a2 ON a2.artist_id = ta2.artist_id
                      WHERE ta2.track_id = t.track_id AND a2.name LIKE %s))
            ORDER BY p.name, p.playlist_id, t.name, t.track_id LIMIT 100""", (uid, uid, like, like, like))

    genres = all_genres()
    return render_template("search.html", kind=kind, q=q, genre=genre, results=results,
                           genres=genres, playlists=my_playlists() if kind == "tracks" else [])


# ---------------------------------------------------------------- friends
@bp.route("/friends/<int:user_id>/add", methods=["POST"])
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
    return redirect(request.referrer or url_for("playlists.home"))


@bp.route("/friends/<int:user_id>/accept", methods=["POST"])
@login_required
def accept_friend(user_id):
    execute("UPDATE friendships SET status = 'accepted' WHERE user_id = %s AND friend_id = %s",
            (user_id, session["user_id"]))
    flash("Friend request accepted.", "ok")
    return redirect(url_for("playlists.home"))
