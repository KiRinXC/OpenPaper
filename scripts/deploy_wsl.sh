#!/bin/sh
set -eu

source_directory=${1:-/mnt/d/Code/Demo/OpenPaper}
target_directory=${2:-/home/ucas/OpenPaper}

if [ ! -d "$source_directory" ]; then
  echo "Source directory does not exist: $source_directory" >&2
  exit 1
fi

case "$target_directory" in
  /home/*/OpenPaper) ;;
  *)
    echo "Target must be an absolute /home/<user>/OpenPaper path" >&2
    exit 1
    ;;
esac

if [ -e "$target_directory" ]; then
  echo "Refusing to overwrite existing target: $target_directory" >&2
  exit 2
fi

mkdir -p "$target_directory"
(
  cd "$source_directory"
  tar \
    --exclude=.git \
    --exclude=.pytest_cache \
    --exclude=__pycache__ \
    --exclude=frontend/node_modules \
    --exclude=frontend/dist \
    --exclude=.env \
    --exclude='secrets/*.txt' \
    -cf - .
) | tar -xf - -C "$target_directory"

if [ -f "$source_directory/.env" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$source_directory/.env"
  set +a
fi

umask 077
mkdir -p "$target_directory/secrets"
printf '%s' "${S2_API_KEY:-}" \
  > "$target_directory/secrets/s2_api_key.txt"
printf '%s' "${OPENALEX_API_KEY:-}" \
  > "$target_directory/secrets/openalex_api_key.txt"

printf 'target=%s\n' "$target_directory"
printf 'files=%s\n' "$(find "$target_directory" -type f | wc -l)"
printf 'database_bytes=%s\n' \
  "$(stat -c %s "$target_directory/data/papers/openpaper.sqlite3")"
printf 's2_secret_bytes=%s\n' \
  "$(stat -c %s "$target_directory/secrets/s2_api_key.txt")"
printf 'openalex_secret_bytes=%s\n' \
  "$(stat -c %s "$target_directory/secrets/openalex_api_key.txt")"
