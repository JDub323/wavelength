"""One-time upgrade: songs imported from Spotify that aren't in the dataset (keeps all data). Safe to run twice.

    python3 migrate_v5.py

Adds tracks.source ('dataset' or 'spotify'). Imported songs that aren't in the dataset are added to tracks
with source = 'spotify' and no audio features, so they can be in playlists without affecting the vibe.
"""
from db import connect, has_column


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
