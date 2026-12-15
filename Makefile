# make unit      unit tests only: no database needed, changes nothing
# make tests     back up the app's database (DB_NAME in .env), run all tests in it, restore it
# make compare   same backup/restore around tests/compare_versions.py (origin/main vs the working tree;
#                make compare OLD=<commit> compares from that commit instead)
#
# `make tests` and `make compare` wipe the live database until the restore at the end, and ask first.
# CONFIRM=yes skips the question; BACKUP_DIR=... picks where backups go (default ~/wavelength-backups).

PYTHON ?= python3
export PYTHON OLD

.PHONY: unit tests compare

unit:
	$(PYTHON) -m unittest discover tests -v

tests:
	sh tests/with_backup.sh tests

compare:
	sh tests/with_backup.sh compare
