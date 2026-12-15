"""One half of compare_versions.py: run one version of the code against one scratch database and record
what it does (pages, flashes, JSON answers, resulting rows). Not a test on its own; see compare_versions.py.

    python tests/compare_driver.py <code_dir> <db_name> <out.json> <dataset.csv> [<loader_dir>]

loader_dir: whose load_data.py and schema.sql build the starting data (default code_dir). compare_versions.py
passes the new version's, so both versions start from identical rows even if the loader itself changed.
"""
import getpass
import io
import json
import os
import random
import re
import subprocess
import sys
import urllib.request

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, TESTS)
from fake_spotify import FakeSpotify, IMPORT_ID, track_obj  # noqa: E402

code_dir, db_name, out_path, dataset = sys.argv[1:5]
loader_dir = sys.argv[5] if len(sys.argv) > 5 else code_dir

# credentials: environment first, then the project's .env (the exported old version has none)
env_file = os.path.join(ROOT, ".env")
if os.path.exists(env_file):
    for line in open(env_file, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
os.environ["DB_NAME"] = db_name
os.environ.pop("SHOW_SQL", None)
getpass.getpass = lambda *a, **k: os.environ.get("DB_PASSWORD", "")  # the scripts prompt when it is empty

record = {"steps": []}
# pin what still varies between two loads with the same seed, so both versions get exactly the same rows:
#  - load_data.py dates activity back from datetime.now(): stop the clock at one fixed moment
#  - every password hash gets a random salt: use a fixed one
#  - loaders before December 2026 also looped over sets, whose order follows each process's hash seed:
#    compare_versions.py runs this driver (and so the load) with PYTHONHASHSEED=0
FROZEN_LOAD = """
import datetime as _dt, os, runpy, sys
import werkzeug.security as _ws
_ws.gen_salt = lambda length: "s" * length
_real = _dt.datetime
class _Frozen(_real):
    @classmethod
    def now(cls, tz=None):
        return _real(2026, 6, 1, 12, 0, 0)
_dt.datetime = _Frozen
loader = os.path.join("scripts", "load_data.py")  # since the December 2026 reorganization
loader = loader if os.path.exists(loader) else "load_data.py"
sys.argv = [loader] + sys.argv[1:]
runpy.run_path(loader, run_name="__main__")
"""
load = subprocess.run([sys.executable, "-c", FROZEN_LOAD, dataset, "--users", "80"], cwd=loader_dir, env=os.environ,
                      capture_output=True, text=True, encoding="utf-8", errors="replace")
assert load.returncode == 0, load.stdout[-1500:] + load.stderr[-1500:]
record["load_tail"] = re.sub(r"in [\d.]+s", "in Ns", load.stdout.strip().splitlines()[-1])

sys.path.insert(0, code_dir)
os.chdir(code_dir)
fake = FakeSpotify()
urllib.request.urlopen = fake

# ---- 3. the app
random.seed(1234)
import pymysql  # noqa: E402

import app as wl  # noqa: E402

conn = pymysql.connect(host=os.environ.get("DB_HOST", "localhost"), port=int(os.environ.get("DB_PORT", 3306)),
                          user=os.environ.get("DB_USER", "root"), password=os.environ.get("DB_PASSWORD", ""),
                          database=db_name, charset="utf8mb4", autocommit=True)


def rows(sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return [list(r) for r in cur.fetchall()]


record["catalog_checksums"] = rows("CHECKSUM TABLE tracks, artists, albums, genres, track_genres, track_artists")
# the synthetic users and their activity, before any step runs: must match, or the steps can't be compared
record["seed_checksums"] = rows("""CHECKSUM TABLE users, friendships, listening_history, playlists, playlist_tracks,
                                   playlist_collaborators, swipes""")

# users: A = most friends, B = one of A's friends, C = not a friend of A
a_id, a_name = rows("""SELECT u.user_id, u.username FROM users u JOIN friendships f
                       ON f.status = 'accepted' AND (f.user_id = u.user_id OR f.friend_id = u.user_id)
                       GROUP BY u.user_id ORDER BY COUNT(*) DESC, u.user_id LIMIT 1""")[0]
b_id, b_name = rows("""SELECT u.user_id, u.username FROM users u JOIN friendships f ON f.status = 'accepted'
                       AND ((f.user_id = %s AND f.friend_id = u.user_id) OR (f.friend_id = %s AND f.user_id = u.user_id))
                       ORDER BY u.user_id LIMIT 1""", (a_id, a_id))[0]
c_id, c_name = rows("""SELECT u.user_id, u.username FROM users u WHERE u.user_id <> %s AND NOT EXISTS (
                         SELECT 1 FROM friendships f WHERE (f.user_id = %s AND f.friend_id = u.user_id)
                                                        OR (f.friend_id = %s AND f.user_id = u.user_id))
                       ORDER BY u.user_id LIMIT 1""", (a_id, a_id, a_id))[0]
popular = [r[0] for r in rows("SELECT track_id FROM tracks WHERE tempo > 0 ORDER BY popularity DESC, track_id LIMIT 12")]
named = rows("""SELECT t.track_id, t.name, MIN(a.name), al.name FROM tracks t
                JOIN track_artists ta ON ta.track_id = t.track_id JOIN artists a ON a.artist_id = ta.artist_id
                LEFT JOIN albums al ON al.album_id = t.album_id
                WHERE t.tempo > 0 AND t.popularity BETWEEN 50 AND 60
                GROUP BY t.track_id ORDER BY t.track_id LIMIT 4""")
jazz = rows("SELECT genre_id FROM genres WHERE name = 'jazz'")[0][0]


fake.import_items = (
    [track_obj(tid, name, artist, album) for tid, name, artist, album in named[:3]]       # exact id
    + [track_obj("TitleMatch000000000001", named[3][1] + " - Remastered 2011", named[3][2], "Other")]  # by title
    + [track_obj("BrandNewSong0000000001", "Brand New Song", "Brand New Artist", "Brand New Album"),
       track_obj("BrandNewSong0000000002", "Another New Song", named[0][2], "Brand New Album")])  # not in catalog

rows("""INSERT INTO spotify_accounts (user_id, spotify_account_id, display_name, access_token, refresh_token,
                                      expires_at, scopes) VALUES (%s, 'fakeacct', 'Fake', 'fake-access',
                                      'fake-refresh', '2100-01-01', '')""", (a_id,))

client = wl.app.test_client()


def norm(html):
    html = re.sub(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?", "TIMESTAMP", html)
    return re.sub(r"\s+", " ", html).strip()


def step(label, method, path, keep_body=True, **kw):
    resp = getattr(client, method)(path, follow_redirects=True, **kw)
    body = resp.get_data(as_text=True)
    record["steps"].append({"label": label, "status": resp.status_code, "final": resp.request.path,
                            "body": norm(body) if keep_body else None})
    return resp


def login(name):
    client.get("/logout")
    step(f"login {name}", "post", "/login", data={"username": name, "password": "password123"})


step("signup", "post", "/signup", data={"username": "refactor_tester", "display_name": "RT",
                                        "password": "secret123", "confirm": "secret123"})
login(a_name)
step("home", "get", "/")
step("search tracks", "get", "/search?type=tracks&q=love")
step("search genre", "get", "/search?type=tracks&q=&genre=jazz")
step("search users", "get", "/search?type=users&q=a")
step("search mine", "get", "/search?type=mine&q=a")
step("own profile", "get", "/profile")
step("friend profile", "get", f"/u/{b_name}")
step("stranger profile", "get", f"/u/{c_name}")
step("spotify page", "get", "/spotify")

step("create vibe playlist", "post", "/playlists",
     data={"name": "Study Jazz", "vibe": "study jazz", "genre_id": "", "languages": ["English"]})
pid = rows("SELECT MAX(playlist_id) FROM playlists")[0][0]
step("create blend", "post", "/playlists", data={"name": "Our Blend", "vibe": "", "blend_with": str(b_id)})
blend = rows("SELECT MAX(playlist_id) FROM playlists")[0][0]
step("create plain", "post", "/playlists", data={"name": "Plain", "genre_id": str(jazz)})
plain = rows("SELECT MAX(playlist_id) FROM playlists")[0][0]

step("playlist page", "get", f"/playlists/{pid}")
step("fill", "post", f"/playlists/{pid}/fill")
step("add track", "post", f"/playlists/{pid}/tracks", data={"track_id": popular[0]})
step("add track again", "post", f"/playlists/{pid}/tracks", data={"track_id": popular[0]})
step("edit target", "post", f"/playlists/{pid}/target",
     data={"energy": "0.3", "valence": "0.4", "danceability": "0.5", "acousticness": "0.8",
           "instrumentalness": "0.7", "tempo": "95", "era_start": "1950", "era_end": "1990", "languages": ["English"]})
step("edit playlist", "post", f"/playlists/{pid}/edit", data={"name": "Study Jazz 2", "genre_id": str(jazz), "vibe": "study jazz"})
step("swipe page", "get", f"/playlists/{pid}/swipe", keep_body=False)
for i, tid in enumerate(popular[1:5]):
    step(f"swipe {i}", "post", f"/playlists/{pid}/swipe", keep_body=False,
         data={"track_id": tid, "liked": "1" if i % 2 == 0 else "0", "exploration": "40"})
step("exploration", "post", "/settings/exploration", data={"exploration": "25"})
step("smooth", "post", f"/playlists/{pid}/smooth")
step("playlist page after", "get", f"/playlists/{pid}")
step("blend page", "get", f"/playlists/{blend}")
step("plain page", "get", f"/playlists/{plain}")
step("invite friend", "post", f"/playlists/{pid}/collaborators", data={"user_id": str(b_id)})
step("invite stranger", "post", f"/playlists/{pid}/collaborators", data={"user_id": str(c_id)})
ids = [r[0] for r in rows("SELECT track_id FROM playlist_tracks WHERE playlist_id = %s ORDER BY track_id", (pid,))]
yr = client.post("/years", json={"ids": ids})
record["steps"].append({"label": "years", "status": yr.status_code, "body": yr.get_json()})
step("import", "post", f"/spotify/import/{IMPORT_ID}")
imported = rows("SELECT MAX(playlist_id) FROM playlists")[0][0]
step("export", "post", f"/playlists/{pid}/spotify/export")
step("export again", "post", f"/playlists/{pid}/spotify/export")
play = client.post("/spotify/play", data={"track_id": popular[0]})
record["steps"].append({"label": "play", "status": play.status_code, "body": play.get_json()})
step("remove track", "post", f"/playlists/{pid}/tracks/{popular[0]}/delete")
step("add friend", "post", f"/friends/{c_id}/add")
step("home after", "get", "/")

login(b_name)
step("B home (shared playlist)", "get", "/")
step("B opens shared", "get", f"/playlists/{pid}")
step("B leaves", "post", f"/playlists/{pid}/collaborators/{b_id}/remove")
login(c_name)
step("C accepts", "post", f"/friends/{a_id}/accept")
login(a_name)
step("delete plain", "post", f"/playlists/{plain}/delete")
step("final profile", "get", "/profile")

# ---- 4. the release-year script, on the linked account (in scripts/ since the reorganization)
sys.path.insert(0, os.path.join(code_dir, "scripts"))
import fetch_release_years  # noqa: E402
sys.argv = ["fetch_release_years.py", "--user", a_name, "--limit", "25", "--rate", "1000"]
out = io.StringIO()
real_stdout, sys.stdout = sys.stdout, out
try:
    fetch_release_years.main()
finally:
    sys.stdout = real_stdout
record["years_script"] = [re.sub(r"~\d+ min|about [\d.]+ hours", "~N", l) for l in out.getvalue().splitlines()
                          if not l.startswith("SPOTIFY ")]

# ---- 5. dumps
record["tables"] = {
    "playlists": rows("""SELECT playlist_id, owner_id, name, genre_id, description, vibe_prompt, vibe_matches,
                                target_energy, target_valence, target_danceability, target_acousticness,
                                target_instrumentalness, target_tempo, era_start, era_end, spotify_source_id
                         FROM playlists ORDER BY playlist_id DESC LIMIT 10"""),
    "playlist_tracks": rows("""SELECT playlist_id, track_id, added_by, position FROM playlist_tracks
                               WHERE playlist_id >= %s ORDER BY playlist_id, track_id""", (pid,)),
    "playlist_genres": rows("SELECT * FROM playlist_genres WHERE playlist_id >= %s ORDER BY 1, 2", (pid,)),
    "playlist_languages": rows("SELECT * FROM playlist_languages WHERE playlist_id >= %s ORDER BY 1, 2", (pid,)),
    "collaborators": rows("SELECT * FROM playlist_collaborators WHERE playlist_id >= %s ORDER BY 1, 2", (pid,)),
    "swipes": rows("SELECT user_id, playlist_id, track_id, liked FROM swipes WHERE playlist_id >= %s ORDER BY swipe_id", (pid,)),
    "friendships": rows("SELECT user_id, friend_id, status FROM friendships WHERE %s IN (user_id, friend_id) ORDER BY 1, 2", (a_id,)),
    "users": rows("SELECT user_id, username, display_name, exploration FROM users WHERE user_id IN (%s, %s, %s) "
                  "OR username = 'refactor_tester' ORDER BY user_id", (a_id, b_id, c_id)),
    "spotify_tracks": rows("SELECT * FROM tracks WHERE source = 'spotify' ORDER BY track_id"),
    "new_artists": rows("SELECT * FROM artists ORDER BY artist_id DESC LIMIT 3"),
    "new_albums": rows("SELECT * FROM albums ORDER BY album_id DESC LIMIT 3"),
    "spotify_track_artists": rows("""SELECT ta.* FROM track_artists ta JOIN tracks t ON t.track_id = ta.track_id
                                     WHERE t.source = 'spotify' ORDER BY 1, 2"""),
    "exports": rows("SELECT playlist_id, user_id, spotify_playlist_id FROM playlist_exports ORDER BY 1, 2"),
    "spotify_accounts": rows("SELECT user_id, spotify_account_id, access_token, refresh_token FROM spotify_accounts"),
    "release_years": rows("SELECT track_id, release_year FROM tracks WHERE release_year IS NOT NULL ORDER BY track_id"),
}
record["ids"] = {"a": a_id, "b": b_id, "c": c_id, "pid": pid, "blend": blend, "plain": plain, "imported": imported}
record["spotify_calls"] = fake.calls
json.dump(record, open(out_path, "w", encoding="utf-8"), indent=1, default=str)
print(f"recorded {len(record['steps'])} steps, {len(record['spotify_calls'])} fake Spotify calls -> {out_path}")
