"""A stand-in for Spotify's servers, installed in place of urllib.request.urlopen (which spotify.py uses).

    fake = FakeSpotify(import_items=[...])
    with mock.patch("urllib.request.urlopen", fake):
        ...                                   # app / script code talks to "Spotify"
    fake.calls                                # ["GET /v1/me/playlists", "PUT /v1/playlists/.../items", ...]

Answers are deterministic: a track's release year is derived from its id (fake_year), the one importable
playlist is IMPORT_ID, and playlists created by an export remember the songs put on them.
"""
import io
import json
import urllib.parse
import zlib

IMPORT_ID = "FakePlaylist0000000001"   # Spotify IDs are 22 characters; the app rejects anything else
CREATED_ID = "NewSpotifyPlaylist0001"


def fake_year(track_id):
    return 1960 + zlib.crc32(track_id.encode()) % 60


def track_obj(track_id, name, artist, album, popularity=40):
    """A Spotify track object the way the Web API sends one."""
    return {"id": track_id, "type": "track", "name": name, "artists": [{"name": artist}], "popularity": popularity,
            "duration_ms": 200000, "explicit": False, "album": {"name": album, "release_date": "2004-03-01"}}


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSpotify:
    def __init__(self, import_items=()):
        self.import_items = list(import_items)
        self.calls = []
        self.bodies = []          # (method, path, parsed JSON body) for requests that sent one
        self.created = {}         # playlist id -> [track ids], for playlists made by an export

    def __call__(self, req, timeout=None, **kw):
        url = req.full_url if hasattr(req, "full_url") else req
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        path = urllib.parse.urlsplit(url).path
        self.calls.append(f"{method} {path}")
        data = getattr(req, "data", None)
        sent = json.loads(data) if data and path.startswith("/v1/") else None
        if sent is not None:
            self.bodies.append((method, path, sent))
        return _Response(json.dumps(self._answer(method, path, sent)).encode() if path != "/v1/me/player/play" else b"")

    def _answer(self, method, path, sent):
        if path == "/api/token":
            return {"access_token": "fake-access", "expires_in": 3600, "refresh_token": "fake-refresh", "scope": ""}
        if path.startswith("/v1/tracks/"):
            track_id = urllib.parse.unquote(path.rsplit("/", 1)[1])
            return {"id": track_id, "album": {"release_date": f"{fake_year(track_id)}-05-01"}}
        if path == "/v1/me":
            return {"id": "fakeuser", "display_name": "Fake User"}
        if path == "/v1/me/playlists" and method == "GET":
            return {"items": [{"id": IMPORT_ID, "name": "Fake Mix", "items": {"total": len(self.import_items)},
                               "images": []}], "next": None}
        if path == "/v1/me/playlists" and method == "POST":
            self.created[CREATED_ID] = []
            return {"id": CREATED_ID}
        if path == f"/v1/playlists/{IMPORT_ID}":
            return {"id": IMPORT_ID, "name": "Fake Mix"}
        if path == f"/v1/playlists/{IMPORT_ID}/items":
            return {"items": [{"item": t} for t in self.import_items], "next": None}
        if path.startswith("/v1/playlists/") and path.endswith("/items"):
            pl = path.split("/")[3]
            songs = self.created.setdefault(pl, [])
            if method == "GET":
                return {"items": [{"item": {"id": t, "type": "track"}} for t in songs], "next": None}
            ids = [uri.rsplit(":", 1)[1] for uri in sent["uris"]]
            songs[:] = ids if method == "PUT" else songs + ids
            return {"snapshot_id": "snap"}
        raise AssertionError(f"FakeSpotify: unexpected call {method} {path}")
