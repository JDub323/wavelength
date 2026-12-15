"""A user's taste: friendships, the Wrapped-style profile, taste matches between friends, and Blends."""
import math

from flask import g, session

from core import vibes
from core.catalog import catalog_stats
from core.playlists import set_target
from core.sql import ARTISTS_OF, AVG_SOUND, FRIEND_IDS, MY_SONGS, execute, insert_rows, query

SOUND_WORDS = {  # feature -> (more, less)
    "energy": ("more energetic", "calmer"), "valence": ("happier", "moodier"),
    "danceability": ("more danceable", "less danceable"), "acousticness": ("more acoustic", "more electronic"),
    "instrumentalness": ("more instrumental", "more vocal"), "tempo": ("faster", "slower"),
}
SOUND_LABELS = {"energy": "Energy", "valence": "Mood", "danceability": "Dance", "acousticness": "Acoustic",
                "instrumentalness": "Instrumental", "tempo": "Tempo"}


def are_friends(a, b):
    return query("""SELECT 1 AS x FROM friendships WHERE status = 'accepted'
                    AND ((user_id = %s AND friend_id = %s) OR (user_id = %s AND friend_id = %s))""",
                 (a, b, b, a), one=True) is not None


def time_of_day(hour):
    return ("a night owl" if hour < 5 or hour >= 22 else "an early bird" if hour < 9
            else "a daytime listener" if hour < 17 else "an evening listener")


def personality(energy_pct, mood_pct):
    """Two-word label from where the user's music sits on energy and mood (percentiles vs the catalog)."""
    if energy_pct >= 50:
        return ("Bright & Bold", "high-energy and upbeat") if mood_pct >= 50 else ("Dark & Driven", "intense and moody")
    return ("Sunny & Laid-back", "relaxed and cheerful") if mood_pct >= 50 else ("Moody & Mellow", "soft and reflective")


def average_sound(uid):
    """(how many of the user's songs have audio data, their average sound {feature: value}, or None if none do).
    Kept for the rest of the request: the profile page needs it for both the summary and the taste match."""
    cache = g.setdefault("average_sound", {})
    if uid not in cache:
        row = query(f"""SELECT COUNT(*) AS n, {AVG_SOUND} FROM ({MY_SONGS}) m JOIN tracks t ON t.track_id = m.track_id
                        WHERE t.tempo > 0""", (uid, uid, uid), one=True)
        cache[uid] = (row["n"], {f: float(row[f]) for f in vibes.FEATURES} if row["n"] else None)
    return cache[uid]


def profile_data(uid, preview=False):
    """Everything on the profile page, from about ten aggregate queries over the user's songs and activity.
    preview: only what the home page's card shows (sound, vibe, top genres and artists), from four of them."""
    mine = (uid, uid, uid)
    d = {}
    # your sound: the average of your songs, and where that sits in the catalog (percentile per feature)
    d["n_songs"], avg = average_sound(uid)
    if avg:
        below = ", ".join(f"AVG({f} < %s) AS {f}" for f in vibes.FEATURES)
        pct = query(f"SELECT {below} FROM tracks WHERE tempo > 0", [avg[f] for f in vibes.FEATURES], one=True)
        pct = {f: round(100 * float(pct[f])) for f in vibes.FEATURES}
        stats = catalog_stats()
        d["sound"] = [{"label": SOUND_LABELS[f], "value": avg[f], "pct": pct[f],
                       "catalog": stats[f][0], "lo": vibes.BOUNDS[f][0], "hi": vibes.BOUNDS[f][1]}
                      for f in vibes.FEATURES]
        # the headline fact: the feature where you're furthest from the middle of the catalog
        f = max(vibes.FEATURES, key=lambda f: abs(pct[f] - 50))
        more, less = SOUND_WORDS[f]
        # (the page adds "Your music is" / "JJ's music is")
        d["headline"] = f"{more} than {pct[f]}%" if pct[f] >= 50 else f"{less} than {100 - pct[f]}%"
        d["personality"] = personality(pct["energy"], pct["valence"])
        # your vibe: the reference vibe (vibes.ANCHORS) closest to your average sound
        z = lambda f, v: (v - stats[f][0]) / stats[f][1]
        name, *_ = min(vibes.ANCHORS, key=lambda a: sum(w * (z(f, avg[f]) - z(f, a[2][f])) ** 2
                                                         for f, w in vibes.FEATURES.items()))
        d["vibe"] = name

    d["top_genres"] = query(f"""
        SELECT g.name, COUNT(*) AS n FROM ({MY_SONGS}) m
        JOIN track_genres tg ON tg.track_id = m.track_id JOIN genres g ON g.genre_id = tg.genre_id
        GROUP BY g.genre_id ORDER BY n DESC, g.name LIMIT 5""", mine)
    d["top_artists"] = query(f"""
        SELECT a.name, COUNT(*) AS n FROM ({MY_SONGS}) m
        JOIN track_artists ta ON ta.track_id = m.track_id JOIN artists a ON a.artist_id = ta.artist_id
        GROUP BY a.artist_id ORDER BY n DESC, a.name LIMIT 5""", mine)
    if preview:
        return d

    d["counts"] = query("""
        SELECT (SELECT COUNT(*) FROM swipes WHERE user_id = %s) AS swipes,
               (SELECT COALESCE(SUM(liked), 0) FROM swipes WHERE user_id = %s) AS likes,
               (SELECT COUNT(*) FROM playlists WHERE owner_id = %s) AS playlists,
               (SELECT COUNT(*) FROM playlist_tracks WHERE added_by = %s) AS saved,
               (SELECT COUNT(*) FROM listening_history WHERE user_id = %s) AS plays,
               (SELECT COALESCE(SUM(ms_played), 0) DIV 60000 FROM listening_history WHERE user_id = %s) AS minutes,
               (SELECT COUNT(*) FROM friendships WHERE status = 'accepted' AND (user_id = %s OR friend_id = %s))
                   AS friends""", (uid,) * 8, one=True)
    d["genre_count"] = query(f"""
        SELECT COUNT(DISTINCT tg.genre_id) AS n, (SELECT COUNT(*) FROM genres) AS total
        FROM ({MY_SONGS}) m JOIN track_genres tg ON tg.track_id = m.track_id""", mine, one=True)
    d["decade"] = query(f"""
        SELECT FLOOR(t.release_year / 10) * 10 AS decade, COUNT(*) AS n FROM ({MY_SONGS}) m
        JOIN tracks t ON t.track_id = m.track_id WHERE t.release_year IS NOT NULL
        GROUP BY decade ORDER BY n DESC, decade DESC LIMIT 1""", mine, one=True)

    d["top_song"] = query(f"""
        SELECT t.name, {ARTISTS_OF} AS artists, COUNT(*) AS plays, SUM(lh.ms_played) DIV 60000 AS minutes
        FROM listening_history lh JOIN tracks t ON t.track_id = lh.track_id
        WHERE lh.user_id = %s GROUP BY t.track_id ORDER BY minutes DESC, plays DESC, t.track_id LIMIT 1""", (uid,), one=True)
    hour = query("""SELECT HOUR(played_at) AS h, COUNT(*) AS n FROM listening_history WHERE user_id = %s
                    GROUP BY h ORDER BY n DESC, h LIMIT 1""", (uid,), one=True)
    d["listener"] = time_of_day(hour["h"]) if hour else None
    d["latest_like"] = query(f"""
        SELECT t.name, {ARTISTS_OF} AS artists FROM swipes s JOIN tracks t ON t.track_id = s.track_id
        WHERE s.user_id = %s AND s.liked ORDER BY s.swiped_at DESC, s.swipe_id DESC LIMIT 1""", (uid,), one=True)
    d["skipped_genre"] = query("""
        SELECT g.name, SUM(NOT s.liked) AS skips, COUNT(*) AS n FROM swipes s
        JOIN track_genres tg ON tg.track_id = s.track_id JOIN genres g ON g.genre_id = tg.genre_id
        WHERE s.user_id = %s GROUP BY g.genre_id HAVING COUNT(*) >= 3 AND SUM(NOT s.liked) > 0
        ORDER BY SUM(NOT s.liked) / COUNT(*) DESC, skips DESC, g.name LIMIT 1""", (uid,), one=True)
    c = d["counts"]
    if c["swipes"]:
        rate = round(100 * int(c["likes"]) / int(c["swipes"]))
        d["swiper"] = (rate, "an easy crowd" if rate >= 70 else "picky" if rate < 35 else "balanced")
    return d


def friends_of(uid):
    return query(f"""
        SELECT u.user_id, u.username, u.display_name FROM users u
        WHERE u.user_id IN ({FRIEND_IDS})
        ORDER BY u.username""", (uid, uid))


def taste_of(uid):
    """A user's taste from their songs (see MY_SONGS): average sound and the share of songs in each genre."""
    mine = (uid, uid, uid)
    shares = {r["genre_id"]: (r["name"], float(r["share"])) for r in query(f"""
        SELECT tg.genre_id, g.name, COUNT(*) / (SELECT COUNT(*) FROM ({MY_SONGS}) x) AS share
        FROM ({MY_SONGS}) m JOIN track_genres tg ON tg.track_id = m.track_id JOIN genres g ON g.genre_id = tg.genre_id
        GROUP BY tg.genre_id, g.name""", mine * 2)}
    return {"sound": average_sound(uid)[1], "genres": shares}


def taste_match(a, b):
    """0-100: half genre overlap (cosine similarity of genre shares), half how close the two average sounds are
    (weighted distance in std-devs, 0 apart = 100%, 1.5 or more apart = 0%). None if either has no songs."""
    if not a["sound"] or not b["sound"] or not a["genres"] or not b["genres"]:
        return None
    ga, gb = ({g: s for g, (_, s) in t["genres"].items()} for t in (a, b))
    dot = sum(ga[g] * gb.get(g, 0) for g in ga)
    cosine = dot / (math.sqrt(sum(v * v for v in ga.values())) * math.sqrt(sum(v * v for v in gb.values())))
    stats = catalog_stats()
    dist = math.sqrt(sum(w * ((a["sound"][f] - b["sound"][f]) / stats[f][1]) ** 2 for f, w in vibes.FEATURES.items())
                     / sum(vibes.FEATURES.values()))
    return round(100 * (0.5 * cosine + 0.5 * max(0.0, 1 - dist / 1.5)))


def start_blend(playlist_id, friend, use_target=True):
    """Share a new playlist with a friend and start its vibe from both people's taste:
    - target: the midpoint of the two average sounds (each person counts equally, however many songs they have);
    - genres: sqrt(share_a * share_b) (big only when *both* like a genre) plus a little of the plain average,
      scaled so the top genre has weight 1.
    Returns a sentence for the flash message."""
    me = session["user_id"]
    execute("INSERT IGNORE INTO playlist_collaborators (playlist_id, user_id) VALUES (%s, %s)",
            (playlist_id, friend["user_id"]))
    a, b = taste_of(me), taste_of(friend["user_id"])
    match = taste_match(a, b)
    names = {g: n for t in (a, b) for g, (n, _) in t["genres"].items()}
    sa, sb = ({g: s for g, (_, s) in t["genres"].items()} for t in (a, b))
    raw = {g: math.sqrt(sa.get(g, 0) * sb.get(g, 0)) + 0.25 * (sa.get(g, 0) + sb.get(g, 0)) / 2 for g in names}
    top = max(raw.values(), default=0)
    weights = {g: round(w / top, 3) for g, w in sorted(raw.items(), key=lambda kv: -kv[1])[:8] if top and w / top >= 0.15}
    both = [names[g] for g, _ in sorted(((g, sa[g] * sb[g]) for g in sa if g in sb), key=lambda kv: -kv[1])[:3]]

    sounds = [t["sound"] for t in (a, b) if t["sound"]]
    if use_target and sounds:
        set_target(playlist_id, {f: sum(snd[f] for snd in sounds) / len(sounds) for f in vibes.FEATURES})
        insert_rows("playlist_genres", ("playlist_id", "genre_id", "weight"),
                    [(playlist_id, gid, w) for gid, w in weights.items()])
    about = f"Blend of @{session['username']} + @{friend['username']}"
    if match is not None:
        about += f" · {match}% taste match"
    execute("UPDATE playlists SET description = %s WHERE playlist_id = %s", (about[:255], playlist_id))
    msg = f"Blended with @{friend['username']}"
    msg += f" ({match}% taste match)" if match is not None else ""
    if not use_target:
        return msg + ". Your vibe description sets the sound; you both can swipe to shape it."
    if not sounds:
        return msg + ". Neither of you has saved songs yet, so it starts from the average sound."
    return msg + (f": you both like {', '.join(both)}." if both else ": a mix of both your sounds.")
