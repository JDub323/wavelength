"""Fill tracks.release_year from the Spotify Web API so vibes like "90s road trip" can filter by era.

Every album in the database, using a Wavelength user's linked Spotify account (no client secret needed),
in the background so it keeps going after you log out:

    nohup python3 -u scripts/fetch_release_years.py --user YOUR_WAVELENGTH_USERNAME > years.log 2>&1 &
    tail -f years.log          # watch progress (Ctrl+C stops watching, not the script)

Or with the app's client ID and secret instead of a linked account:

    SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... python3 scripts/fetch_release_years.py

Needs a Spotify developer app (https://developer.spotify.com/dashboard). Since February 2026
new apps in Development Mode can only look tracks up one at a time (GET /v1/tracks/{id}), and the
app owner needs Spotify Premium. Every track on an album shares its release date, so this asks
for one track per album - most popular albums first - and copies the year to the whole album.

Stop it any time (Ctrl+C, or kill) and run it again later: it only asks about albums that still have no year.
"""
import argparse
import getpass
import os
import sys
import time
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the project folder, one up
sys.path.insert(0, ROOT)  # so config.py, db.py and core/ import from here

from core import spotify_api as wl_spotify  # noqa: E402  the app's Spotify module: tokens and Web API calls
from db import connect, release_year_update  # noqa: E402


def app_token(client_id, client_secret):
    """Token source for the app's own client ID + secret (client-credentials flow)."""
    def get():
        tokens = wl_spotify.client_credentials(client_id, client_secret)
        return tokens["access_token"], tokens["expires_at"]
    return get


def user_token(conn, username):
    """Token source for a Wavelength user's linked Spotify account (spotify_accounts). Refreshed tokens are saved
    back, so the app keeps working for that user too."""
    with conn.cursor() as cur:
        cur.execute("""SELECT sa.user_id, sa.refresh_token FROM spotify_accounts sa
                       JOIN users u ON u.user_id = sa.user_id WHERE u.username = %s""", (username,))
        row = cur.fetchone()
    if row is None:
        sys.exit(f"@{username} hasn't linked a Spotify account (link it on the app's Spotify page first).")
    user_id = row[0]

    def get():
        with conn.cursor() as cur:  # re-read: the app may have refreshed the token meanwhile
            cur.execute("SELECT refresh_token FROM spotify_accounts WHERE user_id = %s", (user_id,))
            found = cur.fetchone()
        if found is None:
            raise SystemExit(f"\n@{username} unlinked Spotify. Progress is saved - run this again to continue.")
        try:
            tokens = wl_spotify.refresh(found[0])
        except wl_spotify.SpotifyError as e:
            raise SystemExit(f"\nSpotify refused @{username}'s login ({e}). Link Spotify again in the app, "
                             "then run this again - progress is saved.")
        with conn.cursor() as cur:
            cur.execute("""UPDATE spotify_accounts SET access_token = %s, refresh_token = %s,
                           expires_at = FROM_UNIXTIME(%s) WHERE user_id = %s""",
                        (tokens["access_token"], tokens["refresh_token"], int(tokens["expires_at"]), user_id))
        conn.commit()
        return tokens["access_token"], tokens["expires_at"]
    return get


class Spotify:
    MAX_WAIT = 3600  # longest rate-limit pause to sit out before giving up (seconds)

    def __init__(self, get_token):
        self.get_token = get_token
        self.token, self.expires = None, 0

    def _refresh(self):
        self.token, self.expires = self.get_token()

    def release_year(self, track_id):
        """Album release year for a track, or None if Spotify doesn't know it. Raises SystemExit on a long rate limit."""
        for attempt in range(5):
            if time.time() > self.expires:
                self._refresh()
            try:
                return wl_spotify.release_year(
                    wl_spotify.call(self.token, "GET", "/tracks/" + urllib.parse.quote(track_id)))
            except wl_spotify.SpotifyError as e:
                if e.status == 401:
                    self.expires = 0  # token expired early: get a new one
                elif e.status == 429:
                    wait = e.retry_after or 30
                    if wait > self.MAX_WAIT:
                        raise SystemExit(f"\nSpotify rate limit: asked to wait {wait // 60} minutes. "
                                         "Progress is saved - run this again later to continue.")
                    print(f"  rate limited, waiting {wait}s ({time.strftime('%H:%M')}) ...", flush=True)
                    time.sleep(wait + 1)
                elif e.status == 403:
                    raise SystemExit("\nSpotify said 403 Forbidden: the account isn't allowed to use this app "
                                     "(add it under User Management in the Spotify dashboard). Progress is saved.")
                elif e.status in (400, 404):
                    return None
                else:  # server trouble, or Spotify unreachable (status 0): back off and try again
                    time.sleep(2 ** attempt)
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", help="Wavelength username whose linked Spotify account to use (no client secret needed)")
    ap.add_argument("--limit", type=int, help="stop after this many Spotify requests")
    ap.add_argument("--min-popularity", type=int, default=0,
                    help="skip albums whose most popular track is below this (default 0: every album)")
    ap.add_argument("--rate", type=float, default=4.0, help="max requests per second (default 4)")
    args = ap.parse_args()

    conn = connect(ask_password=True)
    if args.user:
        spotify = Spotify(user_token(conn, args.user.lstrip("@")))
    else:
        client_id = os.environ.get("SPOTIFY_CLIENT_ID") or input("Spotify client ID: ").strip()
        client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET") or getpass.getpass("Spotify client secret: ").strip()
        spotify = Spotify(app_token(client_id, client_secret))
    try:
        spotify._refresh()
    except wl_spotify.SpotifyError as e:
        sys.exit(f"Spotify rejected the client ID/secret (HTTP {e.status}).")

    with conn.cursor() as cur:
        # one track per album still missing a year, most popular albums first; tracks with no album go alone
        cur.execute("""
            SELECT t.album_id, MIN(t.track_id), MAX(t.popularity) AS pop
            FROM tracks t
            WHERE t.release_year IS NULL AND t.album_id IS NOT NULL
            GROUP BY t.album_id HAVING MAX(t.popularity) >= %s
            UNION ALL
            SELECT NULL, t.track_id, t.popularity
            FROM tracks t
            WHERE t.release_year IS NULL AND t.album_id IS NULL AND t.popularity >= %s
            ORDER BY pop DESC""", (args.min_popularity, args.min_popularity))
        todo = cur.fetchall()
    if args.limit:
        todo = todo[:args.limit]
    print(f"{len(todo):,} Spotify lookups to do (about {len(todo) / args.rate / 3600:.1f} hours at {args.rate:g}/s)",
          flush=True)

    start, found, gap = time.time(), 0, 1 / args.rate
    try:
        with conn.cursor() as cur:
            for n, (album_id, track_id, _pop) in enumerate(todo, 1):
                t0 = time.time()
                year = spotify.release_year(track_id)
                if year:
                    found += 1
                    cur.execute(*release_year_update(year, album_id, track_id))
                if n % 50 == 0:
                    conn.commit()
                if n % 250 == 0 or n == len(todo):
                    rate = n / (time.time() - start)
                    print(f"  {n:,}/{len(todo):,} looked up, {found:,} years found, "
                          f"~{(len(todo) - n) / rate / 60:.0f} min left", flush=True)
                time.sleep(max(0, gap - (time.time() - t0)))
    except KeyboardInterrupt:
        print("\nstopped - progress saved")
    finally:
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*), SUM(release_year IS NOT NULL) FROM tracks")
            total, dated = cur.fetchone()
        print(f"{int(dated or 0):,} of {total:,} tracks now have a release year")
        conn.close()


if __name__ == "__main__":
    main()
