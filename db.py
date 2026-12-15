"""Database connections and small SQL helpers shared by the web app and the command-line scripts.

Connection settings come from config.py (environment variables or the git-ignored .env file).
"""
import getpass
import sys

import pymysql

from config import DB


def connect(ask_password=False, create_database=False, **options):
    """A new connection to the database in config.DB. Extra keyword arguments go to pymysql.connect.

    ask_password:    prompt for the password if none is set (the command-line scripts, run by hand on db8).
    create_database: create the database first if it is missing and the account may (scripts/load_data.py).
    """
    params = {**DB, "charset": "utf8mb4", **options}
    if ask_password and not params["password"]:
        params["password"] = getpass.getpass(f"MySQL password for {params['user'] or 'your account'}: ")
    if not create_database:
        return pymysql.connect(**params)

    name = params.pop("database")
    conn = pymysql.connect(**params)
    with conn.cursor() as cur:
        try:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET utf8mb4")
        except pymysql.err.OperationalError:
            pass  # no CREATE privilege (e.g. a shared course server) - the database must already exist
    try:
        conn.select_db(name)
    except pymysql.err.OperationalError as e:
        sys.exit(f"Can't use database '{name}': {e.args[1]}\n"
                 "Run  mysql -u <user> -p -e \"SHOW DATABASES;\"  and put one you can access in .env (DB_NAME).")
    return conn


def has_column(cur, table, column):
    """True if `table` in the current database has `column` (the migrations/ upgrades check before adding)."""
    cur.execute("SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s", (table, column))
    return cur.fetchone() is not None


def release_year_update(year, album_id=None, track_id=None):
    """(sql, params) that saves a release year. Every track on an album shares it, so with an album it fills in
    the whole album (tracks that have no year yet); a track without an album gets it alone."""
    if album_id is not None:
        return "UPDATE tracks SET release_year = %s WHERE album_id = %s AND release_year IS NULL", (year, album_id)
    return "UPDATE tracks SET release_year = %s WHERE track_id = %s", (year, track_id)
