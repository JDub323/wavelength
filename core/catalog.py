"""Facts about the whole catalog, computed once per process: feature averages, languages, release years."""
from core import vibes
from core.sql import query

_catalog_stats = None


def catalog_stats():
    """{feature: (mean, std)} over the catalog, used to z-score the distance. Cached per process."""
    global _catalog_stats
    if _catalog_stats is None:
        cols = ", ".join(f"AVG({f}) AS {f}_mean, STDDEV_POP({f}) AS {f}_std" for f in vibes.FEATURES)
        row = query(f"SELECT {cols} FROM tracks WHERE tempo > 0", one=True)
        _catalog_stats = {f: (float(row[f"{f}_mean"]), float(row[f"{f}_std"])) for f in vibes.FEATURES}
    return _catalog_stats


_genre_stats = {}


def genre_stats(genre_ids):
    """{feature: (mean, std)} over the tracks in any of these genres (None for no genres). Cached per process."""
    key = tuple(sorted(genre_ids))
    if not key:
        return None
    if key not in _genre_stats:
        cols = ", ".join(f"AVG(t.{f}) AS {f}_mean, STDDEV_POP(t.{f}) AS {f}_std" for f in vibes.FEATURES)
        row = query(f"""SELECT {cols} FROM tracks t
                        WHERE t.tempo > 0 AND t.track_id IN (SELECT tg.track_id FROM track_genres tg
                                                             WHERE tg.genre_id IN ({', '.join(['%s'] * len(key))}))""",
                    key, one=True)
        if row[f"{next(iter(vibes.FEATURES))}_mean"] is None:
            return None
        _genre_stats[key] = {f: (float(row[f"{f}_mean"]), float(row[f"{f}_std"])) for f in vibes.FEATURES}
    return _genre_stats[key]


_genres = None


def all_genres():
    """Every genre as {genre_id, name}, alphabetical (for the genre pickers). Cached per process."""
    global _genres
    if _genres is None:
        _genres = query("SELECT genre_id, name FROM genres ORDER BY name")
    return _genres


_languages = None


def available_languages():
    """Languages present in the catalog, most common first. Cached per process."""
    global _languages
    if _languages is None:
        _languages = [r["language"] for r in query(
            "SELECT language, COUNT(*) AS n FROM tracks WHERE language IS NOT NULL GROUP BY language ORDER BY n DESC, language")]
    return _languages


def years_loaded():
    """True once fetch_release_years.py has filled in at least some release years."""
    return query("SELECT 1 AS x FROM tracks WHERE release_year IS NOT NULL LIMIT 1", one=True) is not None
