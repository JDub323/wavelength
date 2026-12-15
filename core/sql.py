"""The web app's database access (one connection per request) and the SQL fragments its queries share.

query/execute log every statement so SHOW_SQL=1 can show each page's SQL at the bottom of the page.
"""
import os

import pymysql
from flask import g, session

from core import vibes
from db import connect

# SHOW_SQL=1 shows the SQL each page ran at the bottom of the page (for demos/debugging)
SHOW_SQL = os.environ.get("SHOW_SQL") == "1"

# artists / genres of a track, as one comma-separated string (used inside SELECT lists)
ARTISTS_OF = """(SELECT GROUP_CONCAT(a.name ORDER BY a.name SEPARATOR ', ')
                 FROM track_artists ta JOIN artists a ON a.artist_id = ta.artist_id
                 WHERE ta.track_id = t.track_id)"""
GENRES_OF = """(SELECT GROUP_CONCAT(gg.name ORDER BY gg.name SEPARATOR ', ')
                FROM track_genres tg JOIN genres gg ON gg.genre_id = tg.genre_id
                WHERE tg.track_id = t.track_id)"""
# average sound of a set of tracks t: one AVG column per audio feature
AVG_SOUND = ", ".join(f"AVG(t.{f}) AS {f}" for f in vibes.FEATURES)
# ids of a user's accepted friends, whoever sent the request (params: user_id, user_id)
FRIEND_IDS = """SELECT friend_id FROM friendships WHERE user_id = %s AND status = 'accepted'
                UNION
                SELECT user_id FROM friendships WHERE friend_id = %s AND status = 'accepted'"""
# the playlist p is the user's own or shared with them (params: user_id, user_id)
CAN_EDIT = "(p.owner_id = %s OR p.playlist_id IN (SELECT playlist_id FROM playlist_collaborators WHERE user_id = %s))"
# a playlist's songs pt in their saved (smoothed) order; songs not ordered yet go last, newest first
# (songs added in the same second, e.g. by Fill, by track id, so the order never changes between page loads)
TRACK_ORDER = "pt.position IS NULL, pt.position, pt.added_at DESC, pt.track_id"
# "Your songs": everything a user added to a playlist, swiped right on, or played
MY_SONGS = """SELECT track_id FROM playlist_tracks WHERE added_by = %s
              UNION SELECT track_id FROM swipes WHERE user_id = %s AND liked
              UNION SELECT track_id FROM listening_history WHERE user_id = %s"""


def get_db():
    if "db" not in g:
        g.db = connect(cursorclass=pymysql.cursors.DictCursor)
    return g.db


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


def insert_rows(table, columns, rows, ignore=False):
    """INSERT several rows with one statement (nothing to do if there are none). rows: value tuples in `columns` order."""
    rows = list(rows)
    if rows:
        marks = "(" + ", ".join(["%s"] * len(columns)) + ")"
        execute(f"INSERT {'IGNORE ' if ignore else ''}INTO {table} ({', '.join(columns)}) VALUES "
                + ", ".join([marks] * len(rows)), [value for row in rows for value in row])


def carry_sql_across_redirect(response):
    # A POST usually redirects; stash its SQL so the next page can still display it.
    if SHOW_SQL and response.status_code in (301, 302, 303) and g.get("queries"):
        session["pending_sql"] = g.queries[-4:]  # keep the session cookie under the 4 KB limit
    return response


def inject_globals():
    return {
        "me": session.get("username"),
        "show_sql": SHOW_SQL,
        "sql_log": lambda: session.pop("pending_sql", []) + g.get("queries", []),
    }


def init_app(app):
    """Close each request's connection when it ends, carry the SQL log across redirects, and give every
    template `me`, `show_sql` and `sql_log`."""
    app.teardown_appcontext(close_db)
    app.after_request(carry_sql_across_redirect)
    app.context_processor(inject_globals)
