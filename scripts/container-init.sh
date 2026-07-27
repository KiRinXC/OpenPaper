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
