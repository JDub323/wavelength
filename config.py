"""MySQL connection settings. Edit the defaults here, or set the environment variables."""
import os

DB = {
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": int(os.environ.get("DB_PORT", "3306")),
    "user": os.environ.get("DB_USER", "ikeating"),
    "password": os.environ.get("DB_PASSWORD", "goirish"),
    "database": os.environ.get("DB_NAME", "ikeating"),
}

# Spotify account linking (see README, "Spotify"). The Client ID isn't secret: the app uses PKCE, no client secret.
SPOTIFY = {
    "client_id": os.environ.get("SPOTIFY_CLIENT_ID", "da1d238c0a724e29a4aaa30941354b72"),
    # Spotify only redirects to https (or http://127.0.0.1:PORT for local testing). On db8 this https page,
    # served by the course web server, forwards to the app's /spotify/callback on port 5043.
    "redirect_uri": os.environ.get(
        "SPOTIFY_REDIRECT_URI",
        "https://db8.cse.nd.edu/cse30246/wavelength/Databases_Project/static/spotify-callback.html"),
}
