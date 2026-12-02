#!/bin/sh
# One-time deployment of the reviewed 2026-12-01 repair on the Tencent host.
# The repair CLI refuses to overwrite the mandatory pre-apply backup.
set -eu
repair_dir=/home/ubuntu/OpenPaper-maintenance/20261201-catalog-repair
project_dir=/home/ubuntu/OpenPaper
sudo -n python3 - "$repair_dir" <<'PY'
import json,sqlite3,sys
from pathlib import Path
root=Path(sys.argv[1])
r=json.loads((root/'replay-verified-report.json').read_text())
assert r['before']==r['after']==93561
assert not r['resurrected'] and not r['classification_changes']
assert len(r['dblp'])==7 and all(not y['inserted'] for y in r['dblp'])
assert len(r['official']['runs'])==12
assert all(not x['inserted'] and not x['errors'] and not x['review'] for x in r['official']['runs'])
assert not (root/'database-pre-apply.sqlite3').exists()
db='/var/lib/docker/volumes/openpaper_openpaper-data/_data/papers/openpaper.sqlite3'
with sqlite3.connect('file:'+db+'?mode=ro',uri=True) as c:
    assert not c.execute("SELECT 1 FROM job_runs WHERE status='running'").fetchone()
    assert not c.execute("SELECT 1 FROM job_requests WHERE status IN ('pending','claimed','running')").fetchone()
print('replay and idle-worker deployment checks passed',flush=True)
PY
cd "$project_dir"
sudo -n docker compose -f compose.yaml -f compose.public.yaml stop worker web
sudo -n docker run --rm --user 0 --network none \
  -v openpaper_openpaper-data:/app/data -v "$repair_dir:/repair" \
  openpaper:catalog-repair-20261201 python -u -m openpaper.catalog_repair \
  /app/data/papers/openpaper.sqlite3 \
  /repair/release/docs/audits/2026-12-01/catalog-repair.json.gz \
  --apply --backup /repair/database-pre-apply.sqlite3 --report /repair/production-report.json
sudo -n python3 - "$repair_dir" <<'PY'
import os,sys
from pathlib import Path
root=Path(sys.argv[1])
db=Path('/var/lib/docker/volumes/openpaper_openpaper-data/_data/papers/openpaper.sqlite3')
for suffix in ('','-wal','-shm'):
    p=Path(str(db)+suffix)
    if p.exists():os.chown(p,10001,10001)
(root/'database-pre-apply.sqlite3').chmod(0o600)
PY
cp "$repair_dir"/release/openpaper/*.py "$project_dir/openpaper/"
cp "$repair_dir/release/config/venues.json" "$project_dir/config/venues.json"
cp -a "$repair_dir/release/frontend/src/." "$project_dir/frontend/src/"
cp -a "$repair_dir/release/frontend/dist/." "$project_dir/frontend/dist/"
cp "$repair_dir"/release/tests/*.py "$project_dir/tests/"
cp "$repair_dir"/release/scripts/*catalog*.py "$project_dir/scripts/"
cp "$repair_dir/release/deploy/catalog-repair-rollback.sh" "$repair_dir/rollback.sh"
sudo -n docker image tag openpaper:catalog-repair-20261201 openpaper:local
sudo -n docker compose -f compose.yaml -f compose.public.yaml up -d --no-build --no-deps web worker
sudo -n docker compose -f compose.yaml -f compose.public.yaml exec -T gateway nginx -s reload
sudo -n docker compose -f compose.yaml -f compose.public.yaml ps
