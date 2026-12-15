"""One-time upgrade for Spotify account linking (keeps all data). Safe to run more than once.

    python3 database/migrations/004_spotify_accounts.py

Adds spotify_accounts, playlist_exports and playlists.spotify_source_id.
"""
import os
import sys

# the project folder is two up (database/migrations/): config.py, db.py and core/ import from there
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from db import connect, has_column  # noqa: E402


def main():
    conn = connect(ask_password=True)
    with conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS spotify_accounts (
                           user_id            INT PRIMARY KEY,
                           spotify_account_id VARCHAR(64)  NOT NULL UNIQUE,
                           display_name       VARCHAR(255),
                           access_token       TEXT         NOT NULL,
                           refresh_token      TEXT,
                           expires_at         DATETIME     NOT NULL,
                           scopes             VARCHAR(512),
                           linked_at          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                           FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        cur.execute("""CREATE TABLE IF NOT EXISTS playlist_exports (
                           playlist_id         INT NOT NULL,
                           user_id             INT NOT NULL,
                           spotify_playlist_id VARCHAR(64) NOT NULL,
                           exported_at         DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                           PRIMARY KEY (playlist_id, user_id),
                           FOREIGN KEY (playlist_id) REFERENCES playlists(playlist_id) ON DELETE CASCADE,
                           FOREIGN KEY (user_id)     REFERENCES users(user_id) ON DELETE CASCADE
                       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        if not has_column(cur, "playlists", "spotify_source_id"):
            cur.execute("ALTER TABLE playlists ADD COLUMN spotify_source_id VARCHAR(64)")
            print("added playlists.spotify_source_id")
        conn.commit()
        print("spotify_accounts and playlist_exports are ready")
    conn.close()
    print("done")


if __name__ == "__main__":
    main()
