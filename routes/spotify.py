"""Spotify: link an account, import a playlist, save (export) a playlist, play a song, look up release years."""
from datetime import datetime

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from core import spotify_api as spotify
from core import vibes
from core.playlists import ordered_track_ids, playlist_or_404
from core.spotify_account import SPOTIFY_ID_RE, SpotifyNotLinked, spotify_link, spotify_problem, spotify_token
from core.spotify_import import add_spotify_tracks, match_catalog
from core.sql import AVG_SOUND, execute, insert_rows, query
from db import release_year_update
from routes.auth import login_required

bp = Blueprint("spotify", __name__)
IMPORT_MAX = 1000     # songs read from one Spotify playlist


def already_in_wavelength(user_id):
    """{spotify playlist id: wavelength playlist id} for Spotify playlists this user already has in Wavelength:
    ones they imported, and ones they saved (exported) from a Wavelength playlist."""
    rows = query("""SELECT spotify_source_id AS sp_id, playlist_id FROM playlists
                    WHERE owner_id = %s AND spotify_source_id IS NOT NULL
                    UNION ALL
                    SELECT spotify_playlist_id, playlist_id FROM playlist_exports WHERE user_id = %s""",
                 (user_id, user_id))
    found = {}
    for r in rows:
        found.setdefault(r["sp_id"], r["playlist_id"])
    return found


@bp.route("/spotify")
@login_required
def page():
    acct, playlists, problem = spotify_link(), [], None
    if acct:
        try:
            playlists = spotify.paged(spotify_token(), "/me/playlists", {"limit": 50}, 200)
            have = already_in_wavelength(session["user_id"])
            for p in playlists:
                p["wavelength_id"] = have.get(p.get("id"))
                p["total"] = spotify.playlist_total(p)
                p["image"] = (p.get("images") or [{}])[0].get("url") if p.get("images") else None
        except (spotify.SpotifyError, SpotifyNotLinked) as e:
            problem = spotify_problem(e)
            acct = spotify_link()
    return render_template("spotify.html", acct=acct, playlists=playlists, problem=problem,
                           configured=spotify.configured())


@bp.route("/spotify/link")
@login_required
def link_start():
    if not spotify.configured():
        flash("Spotify isn't set up yet: put the app's Client ID in config.py (see README).", "error")
        return redirect(url_for("spotify.page"))
    state, verifier, url = spotify.new_login()
    session["spotify_state"], session["spotify_verifier"] = state, verifier
    return redirect(url)


@bp.route("/spotify/callback")
@login_required
def callback():
    state, verifier = session.pop("spotify_state", None), session.pop("spotify_verifier", None)
    if request.args.get("error"):
        flash(f"Spotify linking cancelled ({request.args['error']}).", "error")
        return redirect(url_for("spotify.page"))
    if not state or request.args.get("state") != state or not request.args.get("code"):
        flash("That Spotify login didn't match this session. Try linking again.", "error")
        return redirect(url_for("spotify.page"))
    try:
        tokens = spotify.exchange_code(request.args["code"], verifier)
        me = spotify.call(tokens["access_token"], "GET", "/me")
    except spotify.SpotifyError as e:
        flash(spotify_problem(e), "error")
        return redirect(url_for("spotify.page"))
    account_id = me.get("account_id") or me["id"]  # Spotify asks apps to link on account_id since May 2026
    taken = query("SELECT user_id FROM spotify_accounts WHERE spotify_account_id = %s AND user_id <> %s",
                  (account_id, session["user_id"]), one=True)
    if taken:
        flash("That Spotify account is already linked to another Wavelength account.", "error")
        return redirect(url_for("spotify.page"))
    execute("""INSERT INTO spotify_accounts (user_id, spotify_account_id, display_name, access_token, refresh_token,
                                             expires_at, scopes) VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE spotify_account_id = VALUES(spotify_account_id),
                   display_name = VALUES(display_name), access_token = VALUES(access_token),
                   refresh_token = VALUES(refresh_token), expires_at = VALUES(expires_at), scopes = VALUES(scopes)""",
            (session["user_id"], account_id, (me.get("display_name") or me.get("id") or "")[:255],
             tokens["access_token"], tokens.get("refresh_token"), datetime.fromtimestamp(tokens["expires_at"]),
             tokens.get("scope", "")[:512]))
    flash(f"Linked Spotify account {me.get('display_name') or me.get('id')}.", "ok")
    return redirect(url_for("spotify.page"))


@bp.route("/spotify/unlink", methods=["POST"])
@login_required
def unlink():
    execute("DELETE FROM spotify_accounts WHERE user_id = %s", (session["user_id"],))
    flash("Unlinked your Spotify account.", "ok")
    return redirect(url_for("spotify.page"))


@bp.route("/spotify/import/<spotify_id>", methods=["POST"])
@login_required
def import_playlist(spotify_id):
    """Copy a Spotify playlist into Wavelength: its songs that are in our catalog, in order, and a vibe
    (target + genre weights) learned from them, so swiping continues in the same style."""
    if not SPOTIFY_ID_RE.match(spotify_id):
        abort(404)
    existing = already_in_wavelength(session["user_id"]).get(spotify_id)
    if existing:
        flash("That Spotify playlist is already in your Wavelength account.", "error")
        return redirect(url_for("playlists.playlist", playlist_id=existing))
    try:
        token = spotify_token()
        info = spotify.call(token, "GET", f"/playlists/{spotify_id}")
        entries = spotify.paged(token, f"/playlists/{spotify_id}/items", {"limit": 100}, IMPORT_MAX)
    except (spotify.SpotifyError, SpotifyNotLinked) as e:
        flash(spotify_problem(e), "error")
        return redirect(url_for("spotify.page"))
    objs = [t for t in map(spotify.track_of, entries) if t and SPOTIFY_ID_RE.match(t["id"])]
    if not objs:
        flash(f"'{info.get('name')}' has no songs to import.", "error")
        return redirect(url_for("spotify.page"))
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
    insert_rows("playlist_tracks", ("playlist_id", "track_id", "added_by", "position"),
                [(playlist_id, tid, session["user_id"], i) for i, tid in enumerate(order)])
    # the vibe: the average sound of the imported songs ...
    sets = ", ".join(f"p.target_{f} = a.{f}" for f in vibes.FEATURES)
    execute(f"""UPDATE playlists p
                JOIN (SELECT {AVG_SOUND} FROM playlist_tracks pt JOIN tracks t ON t.track_id = pt.track_id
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
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/playlists/<int:playlist_id>/spotify/export", methods=["POST"])
@login_required
def export(playlist_id):
    """Sync the playlist to the user's Spotify: same songs, same (smoothed) order. Songs that are on the
    Spotify playlist but not in Wavelength are kept, moved to the end, so nothing is deleted over there."""
    pl = playlist_or_404(playlist_id)
    ids = ordered_track_ids(playlist_id)
    if not ids:
        flash("The playlist is empty.", "error")
        return redirect(url_for("playlists.playlist", playlist_id=playlist_id))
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
            return redirect(url_for("playlists.playlist", playlist_id=playlist_id))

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
        return redirect(url_for("playlists.playlist", playlist_id=playlist_id))

    parts = []
    if added:
        parts.append(f"{added} song{'s' if added != 1 else ''} added")
    if reordered:
        parts.append("order updated")
    if extras:
        parts.append(f"{len(extras)} song{'s' if len(extras) != 1 else ''} only on Spotify kept at the end")
    flash("Synced to Spotify: " + (", ".join(parts) or "order updated") + ".", "ok")
    return redirect(url_for("playlists.playlist", playlist_id=playlist_id))


@bp.route("/spotify/play", methods=["POST"])
@login_required
def play():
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


@bp.route("/years", methods=["POST"])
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
                        current_app.logger.warning("release-year lookup failed: %s %s", e.status, e)
                        break
                    found = None  # Spotify doesn't know this track: skip it
                looked_up += 1
                del todo[album]
                year = spotify.release_year(found)
                if year is None:
                    continue
                execute(*release_year_update(year, None if isinstance(album, tuple) else album, tracks[0]))
                years.update({t: year for t in tracks})
        except SpotifyNotLinked:
            linked = False
    return jsonify(years=years, remaining=len(todo), looked_up=looked_up, linked=linked, problem=problem)
