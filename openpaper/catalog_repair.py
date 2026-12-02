"""Apply a reviewed manifest transactionally, with a mandatory SQLite backup.

Default mode works on a new copy. --apply requires a new --backup path.
"""
from __future__ import annotations
import argparse
import gzip
import hashlib
import json
import sqlite3
from collections import Counter
from pathlib import Path

from openpaper.catalog import (
    CatalogError, merge_papers, register_presentation, register_strong_url,
    resolve_paper_id, set_classification, table_exists,
)
from openpaper.search import ensure_search_schema


def load_manifest(path: Path) -> dict:
    raw=path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix==".gz" else raw)


def backup(source: Path, target: Path) -> None:
    if target.exists() or source.resolve() == target.resolve():
        raise CatalogError("backup/copy destination must be a new file")
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro",uri=True) as src:
        with sqlite3.connect(target) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise CatalogError("backup failed SQLite quick_check")


def stats(connection: sqlite3.Connection) -> dict:
    return {
        "papers":connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0],
        "abstracts":connection.execute("SELECT COUNT(*) FROM papers WHERE abstract IS NOT NULL AND TRIM(abstract)<>''").fetchone()[0],
        "favorites":connection.execute("SELECT COUNT(*) FROM favorites").fetchone()[0],
        "types":[dict(r) for r in connection.execute("SELECT venue,year,record_type,is_in_scope,COUNT(*) AS count FROM papers GROUP BY venue,year,record_type,is_in_scope ORDER BY venue,year,record_type")],
    }


def validate(connection: sqlite3.Connection) -> None:
    result = connection.execute("PRAGMA quick_check").fetchall()
    if len(result)!=1 or result[0][0]!="ok":raise CatalogError(f"SQLite integrity: {result}")
    if connection.execute("PRAGMA foreign_key_check").fetchone():raise CatalogError("foreign key violation")
    for table,foreign,parent in (
        ("paper_external_ids","paper_id","paper_id"),("paper_id_aliases","paper_id","paper_id"),
        ("paper_presentations","paper_id","paper_id"),("paper_classifications","paper_id","paper_id"),
        ("favorites","paper_id","paper_id"),("paper_authors","dblp_key","dblp_key"),
        ("paper_author_affiliations","dblp_key","dblp_key"),
    ):
        if table_exists(connection,table) and connection.execute(f"SELECT 1 FROM {table} c LEFT JOIN papers p ON p.{parent}=c.{foreign} WHERE p.{parent} IS NULL LIMIT 1").fetchone():
            raise CatalogError(f"orphaned rows in {table}")
    if table_exists(connection,"papers_fts"):
        connection.execute("INSERT INTO papers_fts(papers_fts, rank) VALUES('integrity-check', 1)")


def apply_manifest(database: Path, manifest: dict) -> dict:
    # Schema setup is deliberately completed before starting the repair transaction.
    ensure_search_schema(database)
    connection = sqlite3.connect(database,timeout=60)
    connection.row_factory = sqlite3.Row
    try:
        before=stats(connection)
        favorite_rows=[dict(r) for r in connection.execute("SELECT * FROM favorites")]
        report={"before":before,"merges":[],"classified":0}
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("PRAGMA defer_foreign_keys=ON")
            for item in manifest["corrections"]:
                pid=item["paper_id"]
                resolved=resolve_paper_id(connection,pid)
                if resolved!=pid:
                    if resolved:continue
                    raise CatalogError(f"missing correction target {pid}")
                key=connection.execute("SELECT dblp_key FROM papers WHERE paper_id=?",(pid,)).fetchone()[0]
                if key!=item["expected_key"]:raise CatalogError(f"changed correction target {pid}")
                set_classification(connection,pid,item["values"],source_url=item["source_url"],priority=100,evidence=item["evidence"])
                report["classified"]+=1
            for event in manifest.get("presentations",[]):
                event=dict(event)
                url=event.pop("paper_url",None)
                event["paper_id"]=resolve_paper_id(connection,event["paper_id"])
                register_presentation(connection,**event)
                register_strong_url(connection,event["paper_id"],url)
            for item in manifest["merges"]:
                report["merges"].append(merge_papers(connection,**item))
            for row in connection.execute("SELECT paper_id,document_url FROM papers"):
                register_strong_url(connection,row[0],row[1])
            for row in connection.execute("SELECT paper_id,source_url FROM paper_external_ids WHERE source<>'canonical_url'").fetchall():
                register_strong_url(connection,row[0],row[1])
            for old in favorite_rows:
                resolved=resolve_paper_id(connection,old["paper_id"])
                if not connection.execute("SELECT 1 FROM favorites WHERE paper_id=?",(resolved,)).fetchone():
                    raise CatalogError("a favorite was not preserved")
            report["after"]=stats(connection)
            merged=sum(r["status"]=="merged" for r in report["merges"])
            if report["after"]["papers"]!=before["papers"]-merged:raise CatalogError("unexpected paper count")
            validate(connection)
        report["merge_counts"]=dict(Counter(r["status"] for r in report["merges"]))
        report["validation"]="SQLite, foreign keys, child links, favorites, and external-content FTS passed"
        return report
    finally:
        connection.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database",type=Path)
    parser.add_argument("manifest",type=Path)
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--backup",type=Path)
    parser.add_argument("--output-db",type=Path)
    parser.add_argument("--report",required=True,type=Path)
    args=parser.parse_args()
    manifest=load_manifest(args.manifest)
    if args.apply:
        if not args.backup:parser.error("--apply requires --backup")
        backup(args.database,args.backup)
        target=args.database
    else:
        if not args.output_db:parser.error("dry run requires --output-db")
        backup(args.database,args.output_db)
        target=args.output_db
    report=apply_manifest(target,manifest)
    report.update(mode="apply" if args.apply else "copy",manifest_sha256=hashlib.sha256(args.manifest.read_bytes()).hexdigest())
    args.report.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"before":report["before"]["papers"],"after":report["after"]["papers"],"merges":report["merge_counts"],"favorites":report["after"]["favorites"],"validation":report["validation"]}),flush=True)


if __name__ == "__main__":main()
