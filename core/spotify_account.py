"""The current user's linked Spotify account: its token (refreshed when needed) and friendly error messages."""
import re
from datetime import datetime

from flask import session

from core import spotify_api as spotify
from core.sql import execute, query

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
