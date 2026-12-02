"""Remove non-paper and out-of-conference entries from a backed-up library."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path

from openpaper.admission import remove_paper, rejection_reason
from openpaper.catalog_repair import backup, stats, validate
from openpaper.search import ensure_search_schema
from openpaper.venues import load_venue_config


def clean_library(database: Path, config: Path, archive: Path) -> dict:
    _, venues = load_venue_config(config)
    selected = {venue.acronym for venue in venues}
    ensure_search_schema(database)
    connection = sqlite3.connect(database, timeout=60)
    connection.row_factory = sqlite3.Row
    try:
        before = stats(connection)
        removed = []
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in selected)
            rows = connection.execute(
                "SELECT paper_id,venue,record_type,is_in_scope,scope_reason,title,track FROM papers "
                "WHERE is_in_scope<>1 OR record_type NOT IN ('research','position') "
                f"OR venue NOT IN ({placeholders}) ORDER BY dblp_key", tuple(sorted(selected)),
            ).fetchall()
            targets = []
            for row in rows:
                paper = dict(row)
                reason = rejection_reason(paper)
                if paper["venue"] not in selected:
                    reason = "conference_not_selected"
                if reason:
                    targets.append((paper["paper_id"], reason))
            for paper_id, reason in targets:
                result = remove_paper(connection, paper_id, reason, archive_directory=archive)
                if result:
                    removed.append(result)
            connection.execute("DELETE FROM authors WHERE NOT EXISTS (SELECT 1 FROM paper_authors a WHERE a.dblp_pid=authors.dblp_pid)")
            connection.execute("DELETE FROM institutions WHERE NOT EXISTS (SELECT 1 FROM paper_author_affiliations a WHERE a.institution_id=institutions.institution_id)")
            after = stats(connection)
            assert after["papers"] == before["papers"] - len(removed)
            assert after["favorites"] == before["favorites"] - sum(item["favorite_count"] for item in removed)
            assert not connection.execute("SELECT 1 FROM papers WHERE is_in_scope<>1 OR record_type NOT IN ('research','position') LIMIT 1").fetchone()
            validate(connection)
        return {"before": before, "after": after, "removed": removed,
                "reasons": dict(Counter(item["reason"] for item in removed)),
                "validation": "SQLite, foreign keys, FTS, favorites and article-only invariant passed"}
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--config", type=Path, default=Path("config/venues.json"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--output-db", type=Path)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if args.apply:
        if not args.backup:
            parser.error("--apply requires a new --backup path")
        backup(args.database, args.backup)
        target = args.database
    else:
        if not args.output_db:
            parser.error("dry run requires a new --output-db")
        backup(args.database, args.output_db)
        target = args.output_db
    result = clean_library(target, args.config, args.archive)
    args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"before": result["before"]["papers"], "after": result["after"]["papers"],
                      "removed": len(result["removed"]), "favorites": result["after"]["favorites"],
                      "validation": result["validation"]}), flush=True)


if __name__ == "__main__":
    main()
