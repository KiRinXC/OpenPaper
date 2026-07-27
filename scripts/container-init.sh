#!/bin/sh
set -eu

database=/app/data/papers/openpaper.sqlite3
seed=/seed/openpaper.sqlite3

mkdir -p /app/data/papers /app/data/backups

if [ ! -s "$database" ]; then
  if [ ! -s "$seed" ]; then
    echo "OpenPaper seed database is missing: $seed" >&2
    exit 1
  fi
  cp "$seed" "$database"
fi

python -m openpaper clean-abstracts \
  --database "$database"

python -m openpaper build-search-index \
  --database "$database"

# The one-shot initializer runs as root so it can read a host seed whose mode
# is 0600. Hand the persistent database and writable directories back to the
# unprivileged runtime user before web and worker start.
chown openpaper:openpaper /app/data /app/data/backups
chown -R openpaper:openpaper /app/data/papers
