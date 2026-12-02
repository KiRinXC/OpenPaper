"""Validate admission against the complete cached audit, using a disposable DB."""
import gzip
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openpaper.catalog_repair import validate
from openpaper.dblp import upsert_sqlite, classify_paper_scope
from openpaper.publications import sync_prepublication_sources, PublicationSourceError, _sync_one_source
from openpaper.search import search_papers, get_search_facets


database, root, output = map(Path, sys.argv[1:])


def cached(url, **kwargs):
    key = hashlib.sha256(("GET" + url).encode()).hexdigest()[:24]
    meta_path = root / "raw" / (key + ".json")
    if not meta_path.exists():
        raise PublicationSourceError(f"URL not in audit cache: {url}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta["status"] != 200:
        raise PublicationSourceError(f"cached HTTP {meta['status']}: {url}")
    return gzip.decompress((root / "raw" / (key + ".body.gz")).read_bytes()).decode("utf-8")


def snapshot():
    with sqlite3.connect(database) as connection:
        return {row[0]: tuple(row[1:]) for row in connection.execute(
            "SELECT paper_id,venue,year,record_type,is_in_scope,bibliographic_year FROM papers")}


before = snapshot()
report = {"before": len(before), "dblp": [], "official": []}
for year in range(2020, 2027):
    with gzip.open(root / f"dblp-{year}.jsonl.gz", "rt", encoding="utf-8") as stream:
        records = [json.loads(line) for line in stream]
    result = upsert_sqlite(database, records)
    item = {"year": year, "observed": len(records), "admitted": len(result["accepted_keys"]),
            "inserted": len(result["inserted_keys"]), "rejected": len(result["rejected_keys"])}
    report["dblp"].append(item)
    print(json.dumps(item), flush=True)


def traced(*args, **kwargs):
    result = _sync_one_source(*args, **kwargs)
    item = {key: result[key] for key in ("venue", "fetched", "inserted", "updated", "matched_published", "rejected", "errors")}
    report["official"].append(item)
    print(json.dumps(item), flush=True)
    return result


with patch("openpaper.publications._request_text", side_effect=cached), \
     patch("openpaper.publications._request_text_via_reader", return_value=None), \
     patch("openpaper.publications._sync_one_source", side_effect=traced):
    sync_prepublication_sources(database, Path("/app/config/venues.json"), year=2026)
classify_paper_scope(Path("/app/config/venues.json"), database)
after = snapshot()
report.update(after=len(after), added_ids=sorted(after.keys() - before.keys()),
              missing_ids=sorted(before.keys() - after.keys()),
              changed_ids=[key for key in before.keys() & after.keys() if before[key] != after[key]])
with sqlite3.connect(database) as connection:
    connection.row_factory = sqlite3.Row
    validate(connection)
    report["non_paper_rows"] = connection.execute(
        "SELECT COUNT(*) FROM papers WHERE is_in_scope<>1 OR record_type NOT IN ('research','position')").fetchone()[0]
    report["favorites"] = connection.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
    report["merge_history"] = connection.execute("SELECT COUNT(*) FROM paper_merge_history").fetchone()[0]
report["search_total"] = get_search_facets(database)["total_papers"]
report["asplos_2026_catalog"] = search_papers(database, venues=["ASPLOS"], year=2026)["total"]
report["asplos_2026_presentations"] = search_papers(database, venues=["ASPLOS"], year=2026, year_basis="presentation")["total"]
output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({key: value for key, value in report.items() if key not in {"dblp", "official"}}), flush=True)
assert not report["added_ids"] and not report["missing_ids"] and not report["changed_ids"]
assert report["non_paper_rows"] == 0
assert not any(item["errors"] for item in report["official"])
