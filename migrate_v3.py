"""One-time upgrade for smoother vibes and Smooth transitions (keeps all data). Safe to run more than once.

    DB_USER=ikeating python3 migrate_v3.py      # asks for the MySQL password

Adds playlist_genres.required (genres a playlist is limited to) and playlist_tracks.position
(the order Smooth transitions saves), then marks the genres existing playlists already named.
"""
import vibes
from db import connect, has_column


def main():
    conn = connect(ask_password=True)
    with conn.cursor() as cur:
        if not has_column(cur, "playlist_genres", "required"):
            cur.execute("ALTER TABLE playlist_genres ADD COLUMN required BOOLEAN NOT NULL DEFAULT FALSE")
            print("added playlist_genres.required")
        if not has_column(cur, "playlist_tracks", "position"):
            cur.execute("ALTER TABLE playlist_tracks ADD COLUMN position INT")
            print("added playlist_tracks.position")

        # the genre picked in each playlist's dropdown, and any genre its vibe prompt names, become required
        cur.execute("""INSERT INTO playlist_genres (playlist_id, genre_id, weight, required)
                       SELECT playlist_id, genre_id, 1.0, TRUE FROM playlists WHERE genre_id IS NOT NULL
                       ON DUPLICATE KEY UPDATE required = TRUE""")
        cur.execute("SELECT genre_id, name FROM genres")
        genre_ids = {name: gid for gid, name in cur.fetchall()}
        cur.execute("SELECT playlist_id, vibe_prompt FROM playlists WHERE vibe_prompt IS NOT NULL")
        marked = 0
        for playlist_id, prompt in cur.fetchall():
            required, _, _ = vibes.split_prompt(prompt, genre_ids)
            for name in required:
                cur.execute("""INSERT INTO playlist_genres (playlist_id, genre_id, weight, required)
                               VALUES (%s, %s, 1.0, TRUE) ON DUPLICATE KEY UPDATE required = TRUE""",
                            (playlist_id, genre_ids[name]))
                marked += 1
        conn.commit()
        print(f"marked {marked} genre(s) named in vibe prompts as required")
    conn.close()
    print("done")


if __name__ == "__main__":
    main()
