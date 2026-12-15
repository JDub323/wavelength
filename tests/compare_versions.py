"""Check that two versions of the code behave the same: run both through the same ~50 steps (signup, search,
profiles, vibe/blend/plain playlists, fill, swipes, smoothing, sharing, Spotify import/export/play, release
years, the release-year script; Spotify is faked) and diff every page, JSON answer and resulting row.

    python tests/compare_versions.py --db-a wl_compare_a --db-b wl_compare_b              # main vs working tree
    python tests/compare_versions.py --old 50d896e --new HEAD --db-a wl_compare_a --db-b wl_compare_b

WARNING: each run first loads fresh data into its database, which DROPS AND RECREATES EVERY TABLE
there. Use scratch databases (created if your account may); --db-a and --db-b may be the same one, since the
two runs happen one after the other. The app's own database (DB_NAME) is refused unless you pass
--allow-app-db: only do that after backing it up. Credentials come from .env / the environment as usual.
Takes a few minutes: the catalog is loaded twice.

Both versions start from the same data: the new version's load_data.py and schema.sql load both databases.
Every page is compared by its HTML, so a refactor that changes no behavior shows NO DIFFERENCES.
"""
import argparse
import difflib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)


def export(rev, into):
    """The files of git revision `rev`, written to the folder `into`."""
    archive = subprocess.run(["git", "archive", "--format=tar", rev], cwd=ROOT, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        try:
            tar.extractall(into, filter="data")
        except TypeError:  # Python older than 3.12 (no extraction filters)
            tar.extractall(into)
    return into


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--old", default="origin/main",
                    help="git revision to compare from (default origin/main: run git fetch first so it is current)")
    ap.add_argument("--new", default=None, help="git revision to compare to (default: the working tree as it is)")
    ap.add_argument("--db-a", required=True, help="scratch database for the old version (wiped)")
    ap.add_argument("--db-b", required=True, help="scratch database for the new version (wiped)")
    ap.add_argument("--dataset", default=os.path.join(ROOT, "data", "dataset.csv"))
    ap.add_argument("--allow-app-db", action="store_true", help="allow DB_NAME itself (back it up first!)")
    args = ap.parse_args()

    from config import DB
    if DB["database"] in (args.db_a, args.db_b) and not args.allow_app_db:
        sys.exit(f"{DB['database']} is the app's own database (DB_NAME) and would be wiped. Back it up and pass "
                 "--allow-app-db to use it anyway.")
    if not os.path.exists(args.dataset):
        sys.exit(f"dataset not found: {args.dataset} (use --dataset)")

    def describe(rev):
        return subprocess.run(["git", "log", "-1", "--format=%h %ad %s", "--date=short", rev], cwd=ROOT,
                              capture_output=True, text=True, check=True).stdout.strip()
    print(f"old: {describe(args.old)}")
    print(f"new: {describe(args.new) if args.new else 'the working tree (HEAD ' + describe('HEAD') + ' + edits)'}")

    work = tempfile.mkdtemp(prefix="wl-compare-")
    runs = {"old": (export(args.old, os.path.join(work, "old")), args.db_a),
            "new": (export(args.new, os.path.join(work, "new")) if args.new else ROOT, args.db_b)}
    results = {}
    for name, (code_dir, db_name) in runs.items():
        out = os.path.join(work, f"{name}.json")
        print(f"--- {name}: {args.old if name == 'old' else args.new or 'working tree'} in {db_name}", flush=True)
        subprocess.run([sys.executable, os.path.join(TESTS, "compare_driver.py"), code_dir, db_name, out, args.dataset,
                        runs["new"][0]],  # the new version's loader builds both starting databases
                       check=True, env={**os.environ, "PYTHONHASHSEED": "0"})  # same set order in both runs
        results[name] = json.load(open(out, encoding="utf-8"))

    old, new = results["old"], results["new"]
    if old["seed_checksums"] != new["seed_checksums"] or old["catalog_checksums"] != new["catalog_checksums"]:
        print("The two runs started from different data even though the same loader built both, so their pages "
              f"can't be compared step by step.\n  old: {old['seed_checksums']}\n  new: {new['seed_checksums']}")
        sys.exit(2)
    problems = 0
    for key in ("load_tail", "catalog_checksums", "ids", "years_script", "spotify_calls"):
        if old[key] != new[key]:
            problems += 1
            print(f"DIFF {key}:\n  old: {old[key]}\n  new: {new[key]}")
    for so, sn in zip(old["steps"], new["steps"]):
        for field in ("status", "final", "body"):
            if so.get(field) != sn.get(field):
                problems += 1
                print(f"DIFF step '{so['label']}' {field}:")
                if field == "body" and isinstance(so[field], str):
                    a, b = so[field].replace("> <", ">\n<").splitlines(), sn[field].replace("> <", ">\n<").splitlines()
                    print("\n".join(list(difflib.unified_diff(a, b, "old", "new", lineterm="", n=1))[:40]))
                else:
                    print(f"  old: {so.get(field)}\n  new: {sn.get(field)}")
    for table in old["tables"]:
        if old["tables"][table] != new["tables"][table]:
            problems += 1
            print(f"DIFF table {table}:\n  old: {old['tables'][table][:5]}\n  new: {new['tables'][table][:5]}")

    print(f"\n{len(new['steps'])} steps, {len(new['tables'])} tables, {len(new['spotify_calls'])} fake Spotify calls "
          f"compared (recordings in {work})")
    print("NO DIFFERENCES" if not problems else f"{problems} DIFFERENCE(S)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
