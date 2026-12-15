"""One-time upgrade: songs imported from Spotify that aren't in the dataset (keeps all data). Safe to run twice.

    python3 database/migrations/005_spotify_source.py

Adds tracks.source ('dataset' or 'spotify'). Imported songs that aren't in the dataset are added to tracks
with source = 'spotify' and no audio features, so they can be in playlists without affecting the vibe.
"""
import os
import sys

# the project folder is two up (database/migrations/): config.py, db.py and core/ import from there
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from db import connect, has_column  # noqa: E402


def main():
    conn = connect(ask_password=True)
    with conn.cursor() as cur:
        if not has_column(cur, "tracks", "source"):
            print("adding tracks.source (can take a minute on the full catalog) ...")
            cur.execute("ALTER TABLE tracks ADD COLUMN source ENUM('dataset', 'spotify') NOT NULL DEFAULT 'dataset'")
            print("added tracks.source")
        conn.commit()
    conn.close()
    print("done")


if __name__ == "__main__":
    main()
