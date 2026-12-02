"""Replay retained metadata against a repaired disposable DB; never use live DB."""
import gzip
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from openpaper.catalog_repair import validate, load_manifest
from openpaper.catalog import resolve_paper_id
from openpaper.dblp import upsert_sqlite, classify_paper_scope
from openpaper.publications import sync_prepublication_sources, PublicationSourceError
from openpaper.publications import _sync_one_source
from openpaper.search import search_papers, get_paper, get_search_facets


database,root,manifest_path,output = map(Path,sys.argv[1:])
manifest=load_manifest(manifest_path)
def cached(url,**kwargs):
    key=hashlib.sha256(("GET"+url).encode()).hexdigest()[:24]
    meta_path=root/"raw"/(key+".json")
    if not meta_path.exists():raise PublicationSourceError(f"URL not in audit cache: {url}")
    meta=json.loads(meta_path.read_text(encoding="utf-8"))
    if meta["status"]!=200:raise PublicationSourceError(f"cached HTTP {meta['status']}: {url}")
    return gzip.decompress((root/"raw"/(key+".body.gz")).read_bytes()).decode("utf-8")

with sqlite3.connect(database) as c:
    before=c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    baseline={r[0]:r[1:] for r in c.execute("SELECT paper_id,record_type,venue,bibliographic_year,is_in_scope FROM papers")}
results={"before":before,"dblp":[]}
for year in range(2020,2027):
    with gzip.open(root/f"dblp-{year}.jsonl.gz","rt",encoding="utf-8") as f:records=[json.loads(line) for line in f]
    report=upsert_sqlite(database,records)
    results["dblp"].append({"year":year,"records":len(records),"inserted":len(report["inserted_keys"]),"reconciled":len(report["reconciled"])})
    print(json.dumps(results["dblp"][-1]),flush=True)
def traced_source(*args,**kwargs):
    item=_sync_one_source(*args,**kwargs)
    print(json.dumps({key:item[key] for key in ('venue','fetched','inserted','updated','matched_published','review','errors')},ensure_ascii=True),flush=True)
    return item

with patch("openpaper.publications._request_text",side_effect=cached),patch("openpaper.publications._request_text_via_reader",return_value=None),patch("openpaper.publications._sync_one_source",side_effect=traced_source):
    report=sync_prepublication_sources(database,Path("/app/config/venues.json"),year=2026)
results["official"]=report
print(json.dumps(report,ensure_ascii=True)[:1500],flush=True)
classify_paper_scope(Path("/app/config/venues.json"),database)
with sqlite3.connect(database) as c:
    c.row_factory=sqlite3.Row
    validate(c)
    results["after"]=c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    results["classification_changes"]=[]
    for r in c.execute("SELECT paper_id,record_type,venue,bibliographic_year,is_in_scope FROM papers"):
        if r[0] in baseline and tuple(r[1:])!=baseline[r[0]]:
            results["classification_changes"].append({"paper_id":r[0],"before":baseline[r[0]],"after":tuple(r[1:])})
    results["resurrected"]=[m["removed_id"] for m in manifest["merges"] if resolve_paper_id(c,m["removed_id"])!=m["keeper_id"]]
    results["favorites"]=c.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
results["default_search"]=get_search_facets(database)["total_papers"]
results["asplos_2026_catalog"]=search_papers(database,venues=["ASPLOS"],year=2026)["total"]
results["asplos_2026_presentations"]=search_papers(database,venues=["ASPLOS"],year=2026,year_basis="presentation")["total"]
output.write_text(json.dumps(results,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
print(json.dumps({**{k:v for k,v in results.items() if k not in {"official","dblp","classification_changes"}},"classification_changes":len(results["classification_changes"])},ensure_ascii=True),flush=True)
if results["resurrected"] or results["classification_changes"]:raise SystemExit("replay changed reviewed identities/classifications")
