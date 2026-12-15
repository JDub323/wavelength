"""Profiles: a Wrapped-style summary of a user's music, visible to them and their friends."""
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from core.sql import query
from core.taste import are_friends, profile_data, taste_match, taste_of
from routes.auth import login_required

bp = Blueprint("profile", __name__)


@bp.route("/profile")
@login_required
def my_profile():
    return redirect(url_for("profile.profile", username=session["username"]))


@bp.route("/u/<username>")
@login_required
def profile(username):
    user = query("SELECT user_id, username, display_name, created_at, exploration FROM users WHERE username = %s",
                 (username,), one=True)
    if user is None:
        abort(404)
    own = user["user_id"] == session["user_id"]
    if not own and not are_friends(user["user_id"], session["user_id"]):
        flash(f"Only @{username}'s friends can see their profile.", "error")
        return redirect(request.referrer or url_for("playlists.home"))
    link = query("SELECT display_name FROM spotify_accounts WHERE user_id = %s", (user["user_id"],), one=True)
    match = None if own else taste_match(taste_of(session["user_id"]), taste_of(user["user_id"]))
    return render_template("profile.html", user=user, own=own, spotify=link, match=match,
                           **profile_data(user["user_id"]))
