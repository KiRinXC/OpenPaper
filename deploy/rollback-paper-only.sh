#!/bin/sh
# Full rollback; reconcile any later user changes from the saved snapshot.
set -eu
test "${1:-}" = "--restore-pre-cleanup-snapshot" || {
    printf '%s\n' 'Usage: sh rollback-paper-only.sh --restore-pre-cleanup-snapshot'
    exit 2
}
repair_dir=/home/ubuntu/OpenPaper-maintenance/20261201-paper-only
project_dir=/home/ubuntu/OpenPaper
test -s "$repair_dir/database-pre-apply.sqlite3"
cd "$project_dir"
sudo -n docker compose -f compose.yaml -f compose.public.yaml stop worker web
sudo -n python3 - "$repair_dir" <<'PY'
import os,sqlite3,sys
from pathlib import Path
from datetime import datetime,timezone
root=Path(sys.argv[1])
live=Path('/var/lib/docker/volumes/openpaper_openpaper-data/_data/papers/openpaper.sqlite3')
saved=root/('before-rollback-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'.sqlite3')
assert not saved.exists()
with sqlite3.connect(live) as dst:
    with sqlite3.connect(saved) as out:dst.backup(out)
    with sqlite3.connect(root/'database-pre-apply.sqlite3') as src:src.backup(dst)
    assert dst.execute('PRAGMA quick_check').fetchone()[0]=='ok'
    dst.execute('PRAGMA wal_checkpoint(TRUNCATE)')
saved.chmod(0o600)
for suffix in ('','-wal','-shm'):
    p=Path(str(live)+suffix)
    if p.exists():os.chown(p,10001,10001)
seed=root/'seed-before.sqlite3'
if seed.exists():
    with sqlite3.connect(seed) as src,sqlite3.connect('/home/ubuntu/OpenPaper/data/papers/openpaper.sqlite3') as dst:
        src.backup(dst)
PY
tar -xzf "$repair_dir/source-before.tgz" -C "$project_dir"
sudo -n docker image tag openpaper:catalog-repair-20261201 openpaper:local
sudo -n docker compose -f compose.yaml -f compose.public.yaml up -d --no-build --no-deps web worker
sudo -n docker compose -f compose.yaml -f compose.public.yaml exec -T gateway nginx -s reload
