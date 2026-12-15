"""Spotify account linking: OAuth (Authorization Code + PKCE) and the few Web API calls the app uses.

PKCE means the app never needs the client *secret*: only the Client ID, which is safe to commit.
Spotify only redirects to https:// pages (or http://127.0.0.1 for local testing). The app runs on plain
http port 5043, so on db8 Spotify sends the user to static/spotify-callback.html over Apache's https,
and that page forwards the ?code=...&state=... on to /spotify/callback.

API notes (Spotify changelogs, Feb-Dec 2026): playlist items live at /playlists/{id}/items, each entry's
song is in "item" ("track" is deprecated), new playlists are created with POST /me/playlists, and /me no
longer says whether the user has Premium (playback calls just fail with 403 if they don't).
"""
import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from config import SPOTIFY

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = " ".join([
    "playlist-read-private", "playlist-read-collaborative",      # import
    "playlist-modify-public", "playlist-modify-private",         # export
    "user-read-playback-state", "user-modify-playback-state",    # play full songs on the user's Spotify
])


class SpotifyError(Exception):
    def __init__(self, status, message, reason=None, retry_after=None):
        super().__init__(message)
        # retry_after: seconds Spotify asked us to wait (429 rate limits), if it said
        self.status, self.reason, self.retry_after = status, reason, retry_after


def configured():
    return bool(SPOTIFY["client_id"])


# ---------------------------------------------------------------- OAuth (PKCE)
def new_login():
    """(state, code_verifier, authorize URL) for a fresh login attempt."""
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)[:128]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": SPOTIFY["client_id"], "response_type": "code", "redirect_uri": SPOTIFY["redirect_uri"],
        "scope": SCOPES, "state": state, "code_challenge_method": "S256", "code_challenge": challenge,
    })
    return state, verifier, url


def _token_request(fields, secret=None):
    """POST to the token endpoint. With `secret` = (client_id, client_secret) the app authenticates with them
    (client-credentials flow); otherwise it sends the configured Client ID (PKCE flows)."""
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if secret:
        headers["Authorization"] = "Basic " + base64.b64encode(":".join(secret).encode()).decode()
    else:
        fields = {**fields, "client_id": SPOTIFY["client_id"]}
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(fields).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        detail = _error_body(e)
        raise SpotifyError(e.code, detail.get("error_description") or detail.get("error") or str(e),
                           detail.get("error"))
    body["expires_at"] = time.time() + int(body.get("expires_in", 3600)) - 60
    return body


def exchange_code(code, verifier):
    """Tokens for the code Spotify sent back: {access_token, refresh_token, expires_at, scope}."""
    return _token_request({"grant_type": "authorization_code", "code": code,
                           "redirect_uri": SPOTIFY["redirect_uri"], "code_verifier": verifier})


def refresh(refresh_token):
    """New tokens. Spotify may or may not send a new refresh token; keep the old one if not."""
    body = _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
    body.setdefault("refresh_token", refresh_token)
    return body


def client_credentials(client_id, client_secret):
    """An app-only token (no user) from a Client ID + secret: {access_token, expires_at}."""
    return _token_request({"grant_type": "client_credentials"}, secret=(client_id, client_secret))


# ---------------------------------------------------------------- Web API
def _error_body(e):
    try:
        return json.loads(e.read().decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        return {}


def call(token, method, path, params=None, body=None):
    """One Web API request. Returns the parsed JSON (or None for an empty reply); raises SpotifyError."""
    url = path if path.startswith("https://") else API + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
            return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            raw_body = e.read().decode(errors="replace")
            try:
                detail = json.loads(raw_body or "{}").get("error", {})
            except (ValueError, AttributeError):
                detail = {}
            detail = detail if isinstance(detail, dict) else {"message": str(detail)}
            # Spotify sometimes answers with plain text instead of JSON; keep it so the reason isn't lost.
            if not detail.get("message") and raw_body.strip():
                detail["message"] = raw_body.strip()[:300]
            print(f"SPOTIFY {method} {url} -> {e.code} body={raw_body[:300]!r}", flush=True)
            wait = int(e.headers.get("Retry-After", "0") or 0)
            if e.code == 429 and detail.get("reason") != "QUOTA_EXCEEDED" and wait <= 5 and attempt < 2:
                time.sleep(wait or 1)  # brief rate limit: wait and retry
                continue
            raise SpotifyError(e.code, detail.get("message") or str(e), detail.get("reason"), retry_after=wait or None)
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == 2:
                raise SpotifyError(0, f"Couldn't reach Spotify ({e})")
            time.sleep(1)
    return None


def paged(token, path, params, max_items):
    """Every item of a paged endpoint, following "next" links, up to max_items."""
    out, url, first = [], path, True
    while url and len(out) < max_items:
        page = call(token, "GET", url, params if first else None)
        first = False
        out.extend(page.get("items") or [])
        url = page.get("next")
    return out[:max_items]


def track_of(entry):
    """The song in a playlist-items entry, or None (episodes, local files, removed songs)."""
    obj = entry.get("item") or entry.get("track")
    if not obj or obj.get("type", "track") != "track" or obj.get("is_local") or not obj.get("id"):
        return None
    return obj


def release_year(track):
    """Release year of a track object's album, or None when Spotify has no usable date."""
    year = (((track or {}).get("album") or {}).get("release_date") or "")[:4]
    return int(year) if year.isdigit() and 1900 <= int(year) <= 2100 else None


def playlist_total(pl):
    """Song count of a playlist object (the field was renamed from "tracks" to "items" in 2026)."""
    for key in ("items", "tracks"):
        if isinstance(pl.get(key), dict) and "total" in pl[key]:
            return pl[key]["total"]
    return None
