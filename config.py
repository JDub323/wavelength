"""MySQL connection and Spotify settings.

Never put database credentials in this file: it is committed to git. Set them as environment variables
(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME) or in a git-ignored .env file next to this one,
one KEY=value per line.
"""
import os

_env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_file):
    with open(_env_file, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))

DB = {
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": int(os.environ.get("DB_PORT", "3306")),
    "user": os.environ.get("DB_USER", "root"),
    "password": os.environ.get("DB_PASSWORD", ""),
    "database": os.environ.get("DB_NAME", "wavelength"),
}

# Spotify account linking (see README, "Spotify"). The Client ID isn't secret: the app uses PKCE, no client secret.
SPOTIFY = {
    "client_id": os.environ.get("SPOTIFY_CLIENT_ID", "06449afbbe5842589e51023d694c7acc"),
    # Spotify only redirects to https (or http://127.0.0.1:PORT for local testing). On db8 this https page,
    # served by the course web server, forwards to the app's /spotify/callback on port 5043.
    "redirect_uri": os.environ.get(
        "SPOTIFY_REDIRECT_URI",
        "https://db8.cse.nd.edu/cse30246/wavelength/Databases_Project/static/spotify-callback.html"),
}
