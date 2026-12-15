"""Sign up (INSERT), log in (SELECT), log out, and the login_required check the other pages use."""
import functools
import re

from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from core.sql import execute, query

bp = Blueprint("auth", __name__)
USERNAME_RE = re.compile(r"^[a-z0-9_]{3,30}$")


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "error")
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


@bp.route("/signup", methods=["GET", "POST"])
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
            return redirect(url_for("playlists.home"))
    return render_template("signup.html")


@bp.route("/login", methods=["GET", "POST"])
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
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("playlists.home"))
        flash("Invalid username or password.", "error")
    return render_template("login.html")


@bp.route("/logout")
def logout():
    session.clear()
    flash("Logged out.", "ok")
    return redirect(url_for("auth.login"))
