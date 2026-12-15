"""Wavelength web app (Flask + MySQL).

Run:  python app.py   then open db8.cse.nd.edu:5043
Connection settings live in config.py (and .env). The pages are in routes/, the logic they share in core/.
"""
import os

from flask import Flask

from core import sql
from routes import auth, playlists, profile, social, spotify

app = Flask(__name__)
# random per start unless set, so logins reset when the app restarts
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32).hex()
sql.init_app(app)
for module in (auth, playlists, spotify, profile, social):
    app.register_blueprint(module.bp)


@app.template_filter("mmss")
def mmss(ms):
    if not ms:
        return ""
    s = int(ms) // 1000
    return f"{s // 60}:{s % 60:02d}"


if __name__ == "__main__":
    # Listens on every interface (the course server needs that). Debug mode is opt-in (FLASK_DEBUG=1):
    # its in-browser debugger runs any code it is sent, so never turn it on where others can reach the port.
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "5043")),
            debug=os.environ.get("FLASK_DEBUG") == "1")
