"""End-to-end tests against a real MySQL/MariaDB database. Skipped unless TEST_DB_NAME is set.

    TEST_DB_NAME=wavelength_test python -m unittest discover tests -v

WARNING: the tests first run scripts/load_data.py into TEST_DB_NAME, which DROPS AND RECREATES EVERY TABLE in it.
Use a database that holds nothing you need. They refuse to run on the database in DB_NAME (.env / config)
unless TEST_ALLOW_APP_DB=1 is set too: only do that after backing it up, and restore the backup afterwards.
Server, user and password come from .env / environment variables as usual (see README).

    TEST_DATASET=path/to/dataset.csv   the Kaggle CSV (default: data/dataset.csv)
    TEST_DB_REUSE=1                    skip the reload and reuse what a previous run loaded (faster)

Spotify is faked (tests/fake_spotify.py), so no Spotify account or network access is needed.
"""
import glob
import io
import os
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import pymysql

import config
import db
import fake_spotify
from fake_spotify import FakeSpotify, fake_year, track_obj

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_DB = os.environ.get("TEST_DB_NAME")
PASSWORD = "password123"  # every seeded user's password (load_data.DEMO_PASSWORD)
_db_patch = None


def setUpModule():
    global _db_patch
    if not TEST_DB:
        raise unittest.SkipTest("set TEST_DB_NAME to a scratch database to run the database tests")
    if TEST_DB == config.DB["database"] and os.environ.get("TEST_ALLOW_APP_DB") != "1":
        raise RuntimeError(f"TEST_DB_NAME is the app's own database ({TEST_DB}) and the tests would wipe it. "
                           "Back it up, then set TEST_ALLOW_APP_DB=1 to use it anyway (see README, Tests).")
    try:
        db.connect(database=None).close()  # just the login, before spending time on the load
    except pymysql.err.OperationalError as e:
        raise RuntimeError(f"can't log in to MySQL as {config.DB['user']!r} on {config.DB['host']}: {e.args[1]}\n"
                           "Put DB_HOST, DB_USER, DB_PASSWORD and DB_NAME in a .env file in the project folder "
                           "(see README, Setup).") from None
    if os.environ.get("TEST_DB_REUSE") != "1":
        dataset = os.environ.get("TEST_DATASET", os.path.join(ROOT, "data", "dataset.csv"))
        if not os.path.exists(dataset):
            raise unittest.SkipTest(f"dataset not found: {dataset} (set TEST_DATASET)")
        print(f"\nloading {dataset} into {TEST_DB} (drops its tables) ...", file=sys.stderr, flush=True)
        load = subprocess.run([sys.executable, os.path.join("scripts", "load_data.py"), dataset, "--users", "60"], cwd=ROOT,
                              env={**os.environ, "DB_NAME": TEST_DB}, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if load.returncode:
            raise RuntimeError(f"load_data.py failed:\n{load.stdout[-1500:]}\n{load.stderr[-1500:]}")
    _db_patch = mock.patch.dict(config.DB, {"database": TEST_DB})  # db.connect reads config.DB on every call
    _db_patch.start()


def tearDownModule():
    if _db_patch:
        _db_patch.stop()


def sql(statement, params=None):
    """Run one statement on its own autocommit connection; returns the rows as tuples.
    Without params the statement is sent as is, so a literal % (LIKE '%x%') needs no escaping."""
    conn = db.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall()
    finally:
        conn.close()


def no_password_prompt():
    """The scripts ask for the MySQL password when none is configured; answer with the configured one."""
    return mock.patch.object(db.getpass, "getpass", return_value=config.DB["password"])


class DatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app
        cls.app = app
        app.app.testing = True  # an exception in a view fails the test with its traceback, not a bare 500
        # A = the user with the most accepted friends, B = one of those friends, C = not A's friend
        cls.a, cls.a_name = sql("""
            SELECT u.user_id, u.username FROM users u JOIN friendships f
              ON f.status = 'accepted' AND u.user_id IN (f.user_id, f.friend_id)
            GROUP BY u.user_id ORDER BY COUNT(*) DESC, u.user_id LIMIT 1""")[0]
        cls.b, cls.b_name = sql("""
            SELECT u.user_id, u.username FROM users u JOIN friendships f ON f.status = 'accepted'
             AND ((f.user_id = %s AND f.friend_id = u.user_id) OR (f.friend_id = %s AND f.user_id = u.user_id))
            ORDER BY u.user_id LIMIT 1""", (cls.a, cls.a))[0]
        cls.c, cls.c_name = sql("""
            SELECT u.user_id, u.username FROM users u WHERE u.user_id <> %s AND NOT EXISTS (
              SELECT 1 FROM friendships f WHERE (f.user_id = %s AND f.friend_id = u.user_id)
                                             OR (f.friend_id = %s AND f.user_id = u.user_id))
            ORDER BY u.user_id LIMIT 1""", (cls.a, cls.a, cls.a))[0]
        cls.jazz = sql("SELECT genre_id FROM genres WHERE name = 'jazz'")[0][0]

    # ---------------------------------------------------------------- helpers
    def client_for(self, username):
        client = self.app.app.test_client()
        resp = client.post("/login", data={"username": username, "password": PASSWORD})
        self.assertEqual(resp.status_code, 302, f"login as {username} failed")
        return client

    def new_playlist(self, client, **form):
        resp = client.post("/playlists", data={"name": "Test playlist", **form})
        self.assertEqual(resp.status_code, 302)
        return int(re.search(r"/playlists/(\d+)", resp.headers["Location"]).group(1))

    def ordered_ids(self, playlist_id):
        from core.playlists import ordered_track_ids
        with self.app.app.app_context():
            return ordered_track_ids(playlist_id)

    def link_spotify(self, user_id):
        sql("DELETE FROM spotify_accounts WHERE user_id = %s", (user_id,))
        sql("""INSERT INTO spotify_accounts (user_id, spotify_account_id, display_name, access_token, refresh_token,
                                             expires_at, scopes)
               VALUES (%s, %s, 'Fake', 'fake-access', 'fake-refresh', '2100-01-01', '')""", (user_id, f"fake{user_id}"))

    # ---------------------------------------------------------------- db.py and the scripts
    def test_connect_and_has_column(self):
        conn = db.connect()
        try:
            with conn.cursor() as cur:
                self.assertTrue(db.has_column(cur, "tracks", "release_year"))
                self.assertFalse(db.has_column(cur, "tracks", "no_such_column"))
        finally:
            conn.close()

    def test_migrations_can_run_again(self):
        import importlib.util
        scripts = sorted(glob.glob(os.path.join(ROOT, "database", "migrations", "*.py")))
        self.assertEqual(len(scripts), 4, scripts)
        with no_password_prompt(), redirect_stdout(io.StringIO()) as out:
            for path in scripts:  # 002_... to 005_...: names that start with a digit can't be imported by name
                spec = importlib.util.spec_from_file_location(os.path.basename(path)[:-3], path)
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                migration.main()
        self.assertEqual(out.getvalue().splitlines().count("done"), 4)
        self.assertTrue(sql("SELECT COUNT(*) FROM tracks WHERE language IS NOT NULL")[0][0] > 0)

    # ---------------------------------------------------------------- pages
    def test_pages_render(self):
        client = self.client_for(self.a_name)
        for path in ("/", "/search?type=tracks&q=love", "/search?type=tracks&q=&genre=jazz",
                     "/search?type=users&q=a", "/search?type=mine&q=a", f"/u/{self.a_name}", f"/u/{self.b_name}",
                     "/spotify"):
            self.assertEqual(client.get(path).status_code, 200, path)
        resp = client.get(f"/u/{self.c_name}", follow_redirects=True)  # not a friend
        self.assertIn(f"Only @{self.c_name}", resp.get_data(as_text=True))
        self.assertEqual(client.get("/stats").status_code, 404)

    def test_profile_query_counts(self):
        from core import sql as core_sql  # every query() and execute() logs its statement through _log
        client = self.client_for(self.a_name)
        with mock.patch.object(core_sql, "_log", wraps=core_sql._log) as log:
            client.get(f"/u/{self.b_name}")
        sound = [c for c in log.call_args_list if "COUNT(*) AS n, AVG(" in c.args[0]]
        self.assertEqual(len(sound), 2, "the average sound of A and B, each once")
        with mock.patch.object(core_sql, "_log", wraps=core_sql._log) as log:
            self.assertEqual(client.get("/").status_code, 200)
        self.assertFalse([c for c in log.call_args_list if "AS swipes" in c.args[0]],
                         "the home page's card doesn't need the profile's counts")

    # ---------------------------------------------------------------- playlists
    def test_vibe_playlist(self):
        client = self.client_for(self.a_name)
        pid = self.new_playlist(client, name="Study Jazz", vibe="study jazz", languages=["English"])
        self.assertIn((self.jazz, 1), sql("SELECT genre_id, required FROM playlist_genres WHERE playlist_id = %s", (pid,)))
        self.assertEqual(sql("SELECT language FROM playlist_languages WHERE playlist_id = %s", (pid,)), (("English",),))
        self.assertIsNotNone(sql("SELECT target_energy FROM playlists WHERE playlist_id = %s", (pid,))[0][0])
        self.assertEqual(client.get(f"/playlists/{pid}").status_code, 200)

    def test_fill_swipe_smooth(self):
        client = self.client_for(self.a_name)
        pid = self.new_playlist(client, genre_id=str(self.jazz))
        client.post(f"/playlists/{pid}/fill")
        filled = sql("SELECT track_id FROM playlist_tracks WHERE playlist_id = %s", (pid,))
        self.assertTrue(3 <= len(filled) <= 10, len(filled))

        again = client.post(f"/playlists/{pid}/tracks", data={"track_id": filled[0][0]}, follow_redirects=True)
        self.assertIn("already in the playlist", again.get_data(as_text=True))

        card = sql("""SELECT t.track_id FROM tracks t JOIN track_genres tg ON tg.track_id = t.track_id
                      WHERE tg.genre_id = %s AND t.tempo > 0 AND t.track_id NOT IN
                            (SELECT track_id FROM playlist_tracks WHERE playlist_id = %s)
                      ORDER BY t.popularity DESC, t.track_id LIMIT 1""", (self.jazz, pid))[0][0]
        client.post(f"/playlists/{pid}/swipe", data={"track_id": card, "liked": "1", "exploration": "40"})
        self.assertEqual(sql("SELECT liked FROM swipes WHERE playlist_id = %s AND track_id = %s", (pid, card)), ((1,),))
        self.assertTrue(sql("SELECT 1 FROM playlist_tracks WHERE playlist_id = %s AND track_id = %s", (pid, card)))

        client.post(f"/playlists/{pid}/smooth")
        positions = sql("SELECT track_id, position FROM playlist_tracks WHERE playlist_id = %s ORDER BY position", (pid,))
        self.assertEqual([p for _, p in positions], list(range(len(positions))))
        self.assertEqual(self.ordered_ids(pid), [t for t, _ in positions])
        self.assertEqual(client.get(f"/playlists/{pid}").status_code, 200)

    def test_shared_playlist(self):
        owner = self.client_for(self.a_name)
        pid = self.new_playlist(owner, name="Shared test")
        owner.post(f"/playlists/{pid}/collaborators", data={"user_id": str(self.b)})
        refused = owner.post(f"/playlists/{pid}/collaborators", data={"user_id": str(self.c)}, follow_redirects=True)
        self.assertIn("only add friends", refused.get_data(as_text=True))
        self.assertEqual(sql("SELECT user_id FROM playlist_collaborators WHERE playlist_id = %s", (pid,)), ((self.b,),))

        friend = self.client_for(self.b_name)
        self.assertIn("Shared test", friend.get("/").get_data(as_text=True))
        self.assertEqual(friend.get(f"/playlists/{pid}").status_code, 200)
        self.assertEqual(self.client_for(self.c_name).get(f"/playlists/{pid}").status_code, 404)
        friend.post(f"/playlists/{pid}/collaborators/{self.b}/remove")
        self.assertEqual(sql("SELECT COUNT(*) FROM playlist_collaborators WHERE playlist_id = %s", (pid,))[0][0], 0)

    def test_blend(self):
        client = self.client_for(self.a_name)
        pid = self.new_playlist(client, name="Blend test", blend_with=str(self.b))
        self.assertEqual(sql("SELECT user_id FROM playlist_collaborators WHERE playlist_id = %s", (pid,)), ((self.b,),))
        self.assertTrue(sql("SELECT description FROM playlists WHERE playlist_id = %s", (pid,))[0][0]
                        .startswith(f"Blend of @{self.a_name} + @{self.b_name}"))
        weights = [w for (w,) in sql("SELECT weight FROM playlist_genres WHERE playlist_id = %s", (pid,))]
        if weights:
            self.assertAlmostEqual(max(weights), 1.0, places=3)

    # ---------------------------------------------------------------- Spotify (faked)
    def test_spotify_import(self):
        self.link_spotify(self.a)
        named = sql("""
            SELECT t.track_id, t.name, MIN(a.name) FROM tracks t
            JOIN track_artists ta ON ta.track_id = t.track_id JOIN artists a ON a.artist_id = ta.artist_id
            WHERE t.tempo > 0 AND t.popularity BETWEEN 50 AND 60 AND t.source = 'dataset'
              AND t.name NOT LIKE '% - %' AND t.name NOT LIKE '%(%' AND t.name NOT LIKE '%[%'
            GROUP BY t.track_id ORDER BY t.track_id LIMIT 4""")
        items = ([track_obj(tid, name, artist, "Some Album") for tid, name, artist in named[:3]]
                 + [track_obj("TitleMatch000000000001", named[3][1] + " - Remastered 2011", named[3][2], "Other")]
                 + [track_obj("BrandNewSong0000000001", "Brand New Song", "Brand New Artist", "Brand New Album"),
                    track_obj("BrandNewSong0000000002", "Another New Song", named[0][2], "Brand New Album")])
        fake = FakeSpotify(import_items=items)
        client = self.client_for(self.a_name)
        with mock.patch("urllib.request.urlopen", fake):
            resp = client.post(f"/spotify/import/{fake_spotify.IMPORT_ID}")
        self.assertEqual(resp.status_code, 302, resp.get_data(as_text=True)[:500])
        pid = int(re.search(r"/playlists/(\d+)", resp.headers["Location"]).group(1))
        self.assertEqual(sql("SELECT spotify_source_id FROM playlists WHERE playlist_id = %s", (pid,))[0][0],
                         fake_spotify.IMPORT_ID)

        order = self.ordered_ids(pid)
        self.assertEqual(order[:3], [tid for tid, _, _ in named[:3]])  # exact ids, in Spotify's order
        matched = sql("SELECT name FROM tracks WHERE track_id = %s", (order[3],))[0][0]
        self.assertTrue(matched.startswith(named[3][1]), f"matched by title + artist: {matched!r}")
        self.assertEqual(order[4:], ["BrandNewSong0000000001", "BrandNewSong0000000002"])
        new = sql("""SELECT t.source, t.release_year, a.name FROM tracks t
                     JOIN track_artists ta ON ta.track_id = t.track_id JOIN artists a ON a.artist_id = ta.artist_id
                     WHERE t.track_id IN ('BrandNewSong0000000001', 'BrandNewSong0000000002') ORDER BY t.track_id""")
        self.assertEqual(new, (("spotify", 2004, "Brand New Artist"), ("spotify", 2004, named[0][2])))
        self.assertIsNotNone(sql("SELECT target_energy FROM playlists WHERE playlist_id = %s", (pid,))[0][0])

        # importing the same Spotify playlist again goes to the existing copy instead of making another
        with mock.patch("urllib.request.urlopen", fake):
            again = client.post(f"/spotify/import/{fake_spotify.IMPORT_ID}")
        self.assertEqual(again.status_code, 302)
        self.assertTrue(again.headers["Location"].endswith(f"/playlists/{pid}"), again.headers["Location"])
        self.assertEqual(sql("SELECT COUNT(*) FROM playlists WHERE owner_id = %s AND spotify_source_id = %s",
                             (self.a, fake_spotify.IMPORT_ID))[0][0], 1)

    def test_spotify_export_and_play(self):
        self.link_spotify(self.a)
        client = self.client_for(self.a_name)
        pid = self.new_playlist(client, name="Export test", genre_id=str(self.jazz))
        client.post(f"/playlists/{pid}/fill")
        client.post(f"/playlists/{pid}/smooth")
        fake = FakeSpotify()
        with mock.patch("urllib.request.urlopen", fake):
            client.post(f"/playlists/{pid}/spotify/export")
            self.assertEqual(fake.created[fake_spotify.CREATED_ID], self.ordered_ids(pid))
            again = client.post(f"/playlists/{pid}/spotify/export", follow_redirects=True)
            self.assertIn("already up to date", again.get_data(as_text=True))
            played = client.post("/spotify/play", data={"track_id": self.ordered_ids(pid)[0]}).get_json()
        self.assertTrue(played["ok"], played)
        self.assertEqual(sql("SELECT spotify_playlist_id FROM playlist_exports WHERE playlist_id = %s", (pid,)),
                         ((fake_spotify.CREATED_ID,),))

    def test_release_years_in_app(self):
        self.link_spotify(self.a)
        picks = [r[0] for r in sql("""SELECT MIN(track_id) FROM tracks WHERE release_year IS NULL AND album_id IS NOT NULL
                                      GROUP BY album_id ORDER BY album_id LIMIT 3""")]
        with mock.patch("urllib.request.urlopen", FakeSpotify()):
            answer = self.client_for(self.a_name).post("/years", json={"ids": picks}).get_json()
        self.assertEqual(answer["years"], {tid: fake_year(tid) for tid in picks})
        for tid in picks:  # the year went to every track on the album
            self.assertEqual(sql("""SELECT COUNT(*) FROM tracks WHERE album_id = (SELECT album_id FROM tracks WHERE track_id = %s)
                                    AND NOT release_year <=> %s""", (tid, fake_year(tid)))[0][0], 0)

    def test_release_year_script(self):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import fetch_release_years
        self.link_spotify(self.a)
        # the script looks up one track per undated album (its first track id) and dates the whole album;
        # which 5 it picks among equally popular albums isn't fixed, so check every album that changed
        undated = dict(sql("""SELECT album_id, MIN(track_id) FROM tracks
                              WHERE release_year IS NULL AND album_id IS NOT NULL GROUP BY album_id"""))
        undated_singles = {t for (t,) in sql("SELECT track_id FROM tracks WHERE release_year IS NULL AND album_id IS NULL")}
        argv = ["fetch_release_years.py", "--user", self.a_name, "--limit", "5", "--rate", "1000"]
        with mock.patch("urllib.request.urlopen", FakeSpotify()), mock.patch.object(sys, "argv", argv), \
                no_password_prompt(), redirect_stdout(io.StringIO()) as out:
            fetch_release_years.main()
        self.assertIn("now have a release year", out.getvalue())
        dated = {a for (a,) in sql("SELECT DISTINCT album_id FROM tracks WHERE release_year IS NOT NULL "
                                   "AND album_id IS NOT NULL")} & set(undated)
        singles = {t for (t,) in sql("SELECT track_id FROM tracks WHERE release_year IS NOT NULL "
                                     "AND album_id IS NULL")} & undated_singles
        self.assertEqual(len(dated) + len(singles), 5, "five lookups, five albums (or album-less tracks) dated")
        for album_id in dated:
            self.assertEqual(sql("SELECT DISTINCT release_year FROM tracks WHERE album_id = %s", (album_id,)),
                             ((fake_year(undated[album_id]),),))
        self.assertEqual(sql("SELECT access_token FROM spotify_accounts WHERE user_id = %s", (self.a,))[0][0],
                         "fake-access", "the refreshed token is saved for the app")


if __name__ == "__main__":
    unittest.main()
