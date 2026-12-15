#!/bin/sh
# Back up the app's database, run the database tests (or the version comparison) in it, then restore it,
# even if the tests fail or you press Ctrl+C. Used by `make tests` and `make compare`; see the Makefile.
#
#   sh tests/with_backup.sh tests      # unit + database tests
#   sh tests/with_backup.sh compare    # origin/main (or $OLD) vs the working tree
#
# Connection settings come from config.py / .env, exactly as the app reads them. Backups are kept in
# $BACKUP_DIR (default ~/wavelength-backups), outside the web folder. CONFIRM=yes skips the question.
set -u
cd "$(dirname "$0")/.." || exit 1
PYTHON=${PYTHON:-python3}
mode=${1:-tests}

# host, port, user, password, database: the app's own settings
settings=$("$PYTHON" -c 'import shlex; from config import DB; print("\n".join(f"{k}={shlex.quote(str(v))}" for k, v in DB.items()))') \
    || { echo "Couldn't read the settings from config.py / .env." >&2; exit 1; }
eval "$settings"

backup_dir=${BACKUP_DIR:-$HOME/wavelength-backups}
backup="$backup_dir/$database-$(date +%Y%m%d-%H%M%S).sql"

echo "This backs up database '$database' on $host, WIPES it to run the $mode, then restores the backup."
echo "Backup file: $backup"
if [ "${CONFIRM:-}" != "yes" ]; then
    printf "Type yes to go on: "
    read -r answer
    [ "$answer" = "yes" ] || { echo "Stopped, nothing changed."; exit 1; }
fi

# a private option file, so neither tool asks for the password and it never shows in `ps`
umask 077
cnf=$(mktemp) || exit 1
printf '[client]\nhost="%s"\nport=%s\nuser="%s"\npassword="%s"\n' "$host" "$port" "$user" "$password" > "$cnf"
mkdir -p "$backup_dir"

echo "--- backing up $database"
if ! mysqldump --defaults-extra-file="$cnf" --no-tablespaces --single-transaction "$database" > "$backup" \
        || ! tail -n 1 "$backup" | grep -q "Dump completed"; then
    rm -f "$cnf" "$backup"
    echo "The backup failed or is incomplete. Nothing was changed; the tests did not run." >&2
    exit 1
fi
echo "    saved $(wc -c < "$backup") bytes"

restored=no
restore() {
    [ "$restored" = yes ] && return
    restored=yes
    echo "--- restoring $database from $backup"
    if mysql --defaults-extra-file="$cnf" "$database" < "$backup"; then
        echo "    restored"
    else
        echo "RESTORE FAILED. Restore by hand:  mysql -u $user -p $database < $backup" >&2
        status=1
    fi
    rm -f "$cnf"
}
trap 'echo; echo "interrupted"; status=130; restore; exit 130' INT TERM

case "$mode" in
    tests)
        TEST_DB_NAME="$database" TEST_ALLOW_APP_DB=1 "$PYTHON" -m unittest discover tests -v ;;
    compare)
        "$PYTHON" tests/compare_versions.py ${OLD:+--old "$OLD"} --db-a "$database" --db-b "$database" --allow-app-db ;;
    *)
        echo "unknown mode '$mode' (tests or compare)" >&2; false ;;
esac
status=$?

trap - INT TERM
restore
exit "$status"
