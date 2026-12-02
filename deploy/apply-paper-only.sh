#!/bin/sh
set -eu
repair_dir=/home/ubuntu/OpenPaper-maintenance/20261201-paper-only
project_dir=/home/ubuntu/OpenPaper
sudo -n python3 - "$repair_dir" <<'PY'
import hashlib,json,sqlite3,sys,tarfile
from pathlib import Path
root=Path(sys.argv[1])
r=json.loads((root/'replay-report.json').read_text())
assert r['before']==r['after']==90878 and r['favorites']==18
assert not any(r[k] for k in ('added_ids','missing_ids','changed_ids','non_paper_rows'))
assert len(r['official'])==12 and not any(x['errors'] or x['inserted'] for x in r['official'])
assert not (root/'database-pre-apply.sqlite3').exists()
with tarfile.open(root/'source-before.tgz') as tar:
    for member in tar.getmembers():
        if member.isfile() and member.name.startswith(('openpaper/','config/','frontend/src/')) and '__pycache__' not in member.name:
            path=Path('/home/ubuntu/OpenPaper')/member.name
            assert hashlib.sha256(path.read_bytes()).digest()==hashlib.sha256(tar.extractfile(member).read()).digest(),member.name
db='/var/lib/docker/volumes/openpaper_openpaper-data/_data/papers/openpaper.sqlite3'
with sqlite3.connect('file:'+db+'?mode=ro',uri=True) as c:
    assert not c.execute("SELECT 1 FROM job_runs WHERE status='running'").fetchone()
    assert not c.execute("SELECT 1 FROM job_requests WHERE status IN ('pending','claimed','running')").fetchone()
print('verified replay, unchanged source and idle worker',flush=True)
PY
cd "$project_dir"
sudo -n docker compose -f compose.yaml -f compose.public.yaml stop worker web
sudo -n docker run --rm --user 0 --network none \
  -v openpaper_openpaper-data:/app/data -v "$repair_dir:/repair" \
  openpaper:paper-only-20261202 python -u -m openpaper.paper_only \
  /app/data/papers/openpaper.sqlite3 --config /app/config/venues.json \
  --apply --backup /repair/database-pre-apply.sqlite3 \
  --archive /repair/removed-records --report /repair/production-report.json
sudo -n python3 - "$repair_dir" <<'PY'
import os,sys
from pathlib import Path
root=Path(sys.argv[1])
db=Path('/var/lib/docker/volumes/openpaper_openpaper-data/_data/papers/openpaper.sqlite3')
for suffix in ('','-wal','-shm'):
    path=Path(str(db)+suffix)
    if path.exists():os.chown(path,10001,10001)
(root/'database-pre-apply.sqlite3').chmod(0o600)
PY
cp "$repair_dir"/release/openpaper/*.py "$project_dir/openpaper/"
cp -a "$repair_dir/release/frontend/src/." "$project_dir/frontend/src/"
cp -a "$repair_dir/release/frontend/dist/." "$project_dir/frontend/dist/"
cp "$repair_dir"/release/tests/*.py "$project_dir/tests/"
cp "$repair_dir/release/scripts/replay_paper_only.py" "$project_dir/scripts/"
sudo -n docker image tag openpaper:paper-only-20261202 openpaper:local
sudo -n docker compose -f compose.yaml -f compose.public.yaml up -d --no-build --no-deps web worker
sudo -n docker compose -f compose.yaml -f compose.public.yaml exec -T gateway nginx -s reload
sudo -n docker compose -f compose.yaml -f compose.public.yaml ps
