"""Smooth transitions: reorder a playlist so every song flows into the next, the way a DJ plans a set.

The problem: a playlist built by swiping comes out in the order songs were liked, so a calm
acoustic song can be followed by a 170 bpm banger in a clashing key. Finding the best order is
the Traveling Salesman Problem (open path version): 20 songs have 20!/2 ~ 10^18 orders, so
trying them all is impossible.

1. Transition cost (SQL). One self-join over the playlist's songs scores every ordered pair:
   - key:    distance on the Camelot wheel DJs use for harmonic mixing. Same key = 0; one step
             round the wheel or switching to the relative major/minor = 1 (sounds natural);
             further = more. Spotify's key (0-11, C = 0) + mode (1 major, 0 minor) map onto it.
   - tempo:  relative bpm change, in steps of 8%. Half / double time counts as close
             (90 -> 180 bpm feels the same pulse), with a small penalty.
   - energy, mood (valence) and loudness jumps.
2. Ordering (Python):
   - up to EXACT_LIMIT songs: exact answer by Held-Karp dynamic programming, O(n^2 2^n);
   - bigger playlists: nearest-neighbour tours from up to 12 starting songs, each improved with
     2-opt (reverse a stretch) and or-opt (move a run of 1-3 songs) until nothing helps; keep the best.
3. The order is saved in playlist_tracks.position.
"""
import math

EXACT_LIMIT = 12        # Held-Karp up to this many songs (12 songs ~ 0.6M steps)
ROUGH = 6.0             # a transition costing more than this is shown as rough

WEIGHTS = {"key": 1.0, "tempo": 1.0, "energy": 1.2, "valence": 0.6, "loudness": 0.4}
CAPS = {"key": 4.0, "tempo": 4.0}  # one terrible metric shouldn't swamp the others


def camelot_sql(t):
    """SQL for a track's Camelot number (1-12). Major keys: C = 8B, G = 9B ... a fifth up = +1.
    Minor keys share the number of their relative major (A minor = C major = 8)."""
    return (f"(MOD(7 * MOD({t}.musical_key + CASE WHEN {t}.mode = 1 THEN 0 ELSE 3 END, 12) + 7, 12) + 1)")


def camelot_label_sql(t):
    return (f"CASE WHEN {t}.musical_key BETWEEN 0 AND 11 THEN "
            f"CONCAT({camelot_sql(t)}, CASE WHEN {t}.mode = 1 THEN 'B' ELSE 'A' END) END")


def cost_sql(playlist_id):
    """(sql, params): one row per pair of songs in the playlist with the cost of playing one after the other.
    Every part of the cost is symmetric, so each pair is computed once (a < b)."""
    ca, cb = camelot_sql("a"), camelot_sql("b")
    wheel = f"LEAST(MOD({ca} - {cb} + 12, 12), MOD({cb} - {ca} + 12, 12))"   # 0..6 steps round the wheel
    key_cost = f"""CASE WHEN a.musical_key NOT BETWEEN 0 AND 11 OR b.musical_key NOT BETWEEN 0 AND 11 THEN 1.5
                        ELSE LEAST(%s, {wheel} + CASE WHEN a.mode = b.mode THEN 0 ELSE 1 END) END"""
    ratio = "LN(b.tempo / a.tempo)"
    tempo_cost = f"LEAST(%s, LEAST(ABS({ratio}), ABS(ABS({ratio}) - LN(2)) + 0.05) / LN(1.08))"
    sql = f"""
        SELECT a.track_id AS a, b.track_id AS b,
               {key_cost} AS key_cost,
               {tempo_cost} AS tempo_cost,
               ABS(a.energy - b.energy) / 0.15 AS energy_cost,
               ABS(a.valence - b.valence) / 0.25 AS valence_cost,
               ABS(a.loudness - b.loudness) / 4 AS loudness_cost
        FROM playlist_tracks pa JOIN tracks a ON a.track_id = pa.track_id
        JOIN playlist_tracks pb ON pb.playlist_id = pa.playlist_id AND pb.track_id > pa.track_id
        JOIN tracks b ON b.track_id = pb.track_id
        WHERE pa.playlist_id = %s AND a.tempo > 0 AND b.tempo > 0"""
    return sql, [CAPS["key"], CAPS["tempo"], playlist_id]


def cost_matrix(rows):
    """{(a, b): total cost} for both directions, from cost_sql rows."""
    cost = {}
    for r in rows:
        c = sum(WEIGHTS[k] * float(r[f"{k}_cost"]) for k in WEIGHTS)
        cost[r["a"], r["b"]] = cost[r["b"], r["a"]] = c
    return cost


# ---------------------------------------------------------------- ordering
def _held_karp(n, d):
    """Exact cheapest open path through all n nodes. best[mask][j] = cheapest path visiting `mask`, ending at j."""
    full = (1 << n) - 1
    best = [[math.inf] * n for _ in range(1 << n)]
    prev = [[-1] * n for _ in range(1 << n)]
    for j in range(n):
        best[1 << j][j] = 0.0
    for mask in range(1, full + 1):
        row = best[mask]
        for j in range(n):
            here = row[j]
            if here == math.inf:
                continue
            for k in range(n):
                if mask & (1 << k):
                    continue
                nxt = mask | (1 << k)
                c = here + d[j][k]
                if c < best[nxt][k]:
                    best[nxt][k] = c
                    prev[nxt][k] = j
    end = min(range(n), key=lambda j: best[full][j])
    order, mask = [], full
    while end != -1:
        order.append(end)
        end, mask = prev[mask][end], mask & ~(1 << end)
    return order[::-1]


def _length(order, d):
    return sum(d[a][b] for a, b in zip(order, order[1:]))


def _improve(order, d):
    """2-opt and or-opt moves until no move shortens the path. The cost is symmetric, so each move's
    effect is worked out from the 2-3 edges it changes, in O(1)."""
    n = len(order)

    def e(a, b):  # edge cost; a missing end (path start / finish) costs nothing
        return 0.0 if a is None or b is None else d[a][b]

    improved = True
    while improved:
        improved = False
        # 2-opt: reverse order[i..j]; edges (i-1, i) and (j, j+1) become (i-1, j) and (i, j+1)
        for i in range(n - 1):
            for j in range(i + 1, n):
                p = order[i - 1] if i > 0 else None
                q = order[j + 1] if j < n - 1 else None
                if e(p, order[j]) + e(order[i], q) < e(p, order[i]) + e(order[j], q) - 1e-9:
                    order[i:j + 1] = order[i:j + 1][::-1]
                    improved = True
        # or-opt: lift out a run of 1-3 songs and put it back elsewhere (either way round)
        for size in (1, 2, 3):
            i = 0
            while i + size <= n:
                run = order[i:i + size]
                p = order[i - 1] if i > 0 else None
                q = order[i + size] if i + size < n else None
                gain = e(p, run[0]) + e(run[-1], q) - e(p, q)
                rest = order[:i] + order[i + size:]
                best = None
                for pos in range(len(rest) + 1):
                    x = rest[pos - 1] if pos > 0 else None
                    y = rest[pos] if pos < len(rest) else None
                    for piece in (run, run[::-1]):
                        delta = e(x, piece[0]) + e(piece[-1], y) - e(x, y) - gain
                        if delta < -1e-9 and (best is None or delta < best[0]):
                            best = (delta, pos, piece)
                if best:
                    _, pos, piece = best
                    order[:] = rest[:pos] + piece + rest[pos:]
                    improved = True
                i += 1
    return order


def _heuristic(n, d, starts=12):
    """Nearest-neighbour tours from up to `starts` songs, each polished by _improve; the best one wins."""
    best = None
    for start in range(0, n, max(1, n // starts)):
        order, left = [start], set(range(n)) - {start}
        while left:
            nxt = min(left, key=lambda k: d[order[-1]][k])
            order.append(nxt)
            left.remove(nxt)
        order = _improve(order, d)
        if best is None or _length(order, d) < _length(best, d):
            best = order
    return best


def best_order(track_ids, cost):
    """Track ids reordered for the smoothest flow, and the method used ('exact' or 'heuristic')."""
    ids = list(track_ids)
    n = len(ids)
    if n < 3:
        return ids, "exact"  # nothing to reorder
    d = [[0.0 if i == j else cost.get((ids[i], ids[j]), CAPS["key"] + CAPS["tempo"]) for j in range(n)]
         for i in range(n)]
    if n <= EXACT_LIMIT:
        return [ids[i] for i in _held_karp(n, d)], "exact"
    return [ids[i] for i in _heuristic(n, d)], "heuristic"


def summary(order, cost):
    """Average and rough-count over the transitions that can be scored (songs without audio data can't)."""
    steps = [cost[a, b] for a, b in zip(order, order[1:]) if (a, b) in cost]
    return {"total": sum(steps), "avg": sum(steps) / len(steps) if steps else 0,
            "rough": sum(1 for s in steps if s > ROUGH)}
