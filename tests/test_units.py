"""Tests that need no database. Run from the project folder:

    python -m unittest discover tests
"""
import email.message
import io
import os
import re
import runpy
import sys
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest import mock

import flask

import app as wl
import db
from core import spotify_api as spotify
from core import sql
from core.spotify_account import SPOTIFY_ID_RE
from fake_spotify import FakeSpotify

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import fetch_release_years  # noqa: E402  (scripts/ isn't a package)


class SpotifyHelpers(unittest.TestCase):
    def test_release_year(self):
        self.assertEqual(spotify.release_year({"album": {"release_date": "1999-04-01"}}), 1999)
        self.assertEqual(spotify.release_year({"album": {"release_date": "2001"}}), 2001)
        self.assertIsNone(spotify.release_year({"album": {"release_date": "0000"}}))  # Spotify's "unknown"
        self.assertIsNone(spotify.release_year({"album": {}}))
        self.assertIsNone(spotify.release_year(None))

    def test_fake_ids_look_like_spotify_ids(self):
        import fake_spotify
        for spotify_id in (fake_spotify.IMPORT_ID, fake_spotify.CREATED_ID,
                           "TitleMatch000000000001", "BrandNewSong0000000001", "BrandNewSong0000000002"):
            self.assertRegex(spotify_id, SPOTIFY_ID_RE, spotify_id)

    def test_client_credentials_uses_basic_auth(self):
        fake = FakeSpotify()
        seen = []
        with mock.patch("urllib.request.urlopen", lambda req, timeout=None: seen.append(req) or fake(req)):
            tokens = spotify.client_credentials("my-id", "my-secret")
        self.assertEqual(tokens["access_token"], "fake-access")
        self.assertIn("expires_at", tokens)
        req = seen[0]
        self.assertEqual(req.get_header("Authorization"), "Basic bXktaWQ6bXktc2VjcmV0")  # base64("my-id:my-secret")
        self.assertEqual(req.data, b"grant_type=client_credentials")  # no client_id in the body

    def test_rate_limit_carries_retry_after(self):
        headers = email.message.Message()
        headers["Retry-After"] = "120"
        error = urllib.error.HTTPError("https://api.spotify.com/v1/tracks/x", 429, "Too Many Requests", headers,
                                       io.BytesIO(b'{"error": {"message": "slow down"}}'))
        with mock.patch("urllib.request.urlopen", side_effect=error), redirect_stdout(io.StringIO()):
            with self.assertRaises(spotify.SpotifyError) as caught:
                spotify.call("token", "GET", "/tracks/x")
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 120))


class ReleaseYearScript(unittest.TestCase):
    """fetch_release_years.Spotify on top of spotify.call (no network: spotify.call is replaced)."""

    def client(self):
        tokens = iter([("t1", 9e18), ("t2", 9e18)])
        return fetch_release_years.Spotify(lambda: next(tokens))

    def test_year_found(self):
        with mock.patch.object(spotify, "call", return_value={"album": {"release_date": "1987-01-01"}}) as call:
            self.assertEqual(self.client().release_year("abc"), 1987)
        call.assert_called_once_with("t1", "GET", "/tracks/abc")

    def test_unknown_track(self):
        with mock.patch.object(spotify, "call", side_effect=spotify.SpotifyError(404, "not found")):
            self.assertIsNone(self.client().release_year("abc"))

    def test_expired_token_is_refreshed(self):
        answers = [spotify.SpotifyError(401, "expired"), {"album": {"release_date": "2010-01-01"}}]
        with mock.patch.object(spotify, "call", side_effect=answers) as call:
            self.assertEqual(self.client().release_year("abc"), 2010)
        self.assertEqual([c.args[0] for c in call.call_args_list], ["t1", "t2"])

    def test_long_rate_limit_stops(self):
        error = spotify.SpotifyError(429, "slow down", retry_after=fetch_release_years.Spotify.MAX_WAIT + 1)
        with mock.patch.object(spotify, "call", side_effect=error):
            with self.assertRaises(SystemExit):
                self.client().release_year("abc")


class DbHelpers(unittest.TestCase):
    def test_release_year_update(self):
        self.assertEqual(db.release_year_update(1999, album_id=7, track_id="t"),
                         ("UPDATE tracks SET release_year = %s WHERE album_id = %s AND release_year IS NULL", (1999, 7)))
        self.assertEqual(db.release_year_update(1999, track_id="t"),
                         ("UPDATE tracks SET release_year = %s WHERE track_id = %s", (1999, "t")))

    def test_connect_passes_settings(self):
        with mock.patch.dict(db.DB, {"password": "pw"}), mock.patch.object(db.pymysql, "connect") as connect, \
                mock.patch.object(db.getpass, "getpass") as prompt:
            db.connect(ask_password=True, autocommit=True)
        prompt.assert_not_called()  # a password is set: no prompt
        kwargs = connect.call_args.kwargs
        self.assertEqual((kwargs["charset"], kwargs["autocommit"], kwargs["password"]), ("utf8mb4", True, "pw"))

    def test_connect_prompts_for_missing_password(self):
        with mock.patch.dict(db.DB, {"password": ""}), mock.patch.object(db.pymysql, "connect") as connect, \
                mock.patch.object(db.getpass, "getpass", return_value="typed") as prompt:
            db.connect(ask_password=True)
            db.connect()  # the app never prompts
        self.assertEqual(prompt.call_count, 1)
        self.assertEqual([c.kwargs["password"] for c in connect.call_args_list], ["typed", ""])

    def test_connect_creates_database(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        with mock.patch.dict(db.DB, {"database": "wl_test"}), mock.patch.object(db.pymysql, "connect", return_value=conn) as connect:
            self.assertIs(db.connect(create_database=True), conn)
        self.assertNotIn("database", connect.call_args.kwargs)
        cur.execute.assert_called_once_with("CREATE DATABASE IF NOT EXISTS `wl_test` CHARACTER SET utf8mb4")
        conn.select_db.assert_called_once_with("wl_test")


class AppSql(unittest.TestCase):
    def test_insert_rows(self):
        with mock.patch.object(sql, "execute") as execute:
            sql.insert_rows("playlist_tracks", ("playlist_id", "track_id"), [(1, "a"), (1, "b")], ignore=True)
            sql.insert_rows("playlist_tracks", ("playlist_id", "track_id"), [])
        execute.assert_called_once_with(
            "INSERT IGNORE INTO playlist_tracks (playlist_id, track_id) VALUES (%s, %s), (%s, %s)", [1, "a", 1, "b"])

    def test_fragments_take_two_params(self):
        for name in ("CAN_EDIT", "FRIEND_IDS"):
            self.assertEqual(getattr(sql, name).count("%s"), 2, name)


class AppShell(unittest.TestCase):
    def test_links_exist(self):
        """Every url_for in the templates and the routes names a real endpoint (blueprint.view)."""
        used = set()
        for folder in ("templates", "routes", "core"):
            for name in os.listdir(os.path.join(ROOT, folder)):
                if name.endswith((".html", ".py")):
                    with open(os.path.join(ROOT, folder, name), encoding="utf-8") as fh:
                        used |= set(re.findall(r"url_for\(\s*['\"]([\w.]+)['\"]", fh.read()))
        self.assertGreater(len(used), 20)
        self.assertEqual(sorted(used - set(wl.app.view_functions) - {"static"}), [])

    def test_pages_without_database(self):
        client = wl.app.test_client()
        self.assertEqual(client.get("/login").status_code, 200)
        self.assertEqual(client.get("/signup").status_code, 200)
        self.assertEqual(client.get("/").status_code, 302)  # not logged in

    def test_debug_is_opt_in(self):
        runs = []
        with mock.patch.object(flask.Flask, "run", lambda self, **kw: runs.append(kw)):
            for flag in (None, "1"):
                with mock.patch.dict(os.environ):  # restored afterwards
                    os.environ.pop("FLASK_DEBUG", None)
                    if flag:
                        os.environ["FLASK_DEBUG"] = flag
                    runpy.run_path(os.path.join(ROOT, "app.py"), run_name="__main__")
        self.assertEqual([r["debug"] for r in runs], [False, True])


if __name__ == "__main__":
    unittest.main()
