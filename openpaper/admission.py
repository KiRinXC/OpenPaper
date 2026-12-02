"""Admission rules for the paper library; rejected content is not a paper row.

The small exclusion registry contains identifiers and reasons only. Removed
records and their children are backed up separately, outside the SQLite library.
"""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from openpaper.abstracts import normalize_doi
from openpaper.catalog import DEFAULT_TYPES, infer_type, now, strong_url_identity, table_exists


PAPER_SQL = "p.is_in_scope = 1 AND p.record_type IN ('research', 'position')"


def rejection_reason(record: dict, *, expected_venue: str | None = None) -> str | None:
    kind = record.get("record_type") or infer_type(
        str(record.get("title") or ""), record.get("track") or record.get("toc_url")
    )
    if kind not in DEFAULT_TYPES:
        return kind
    if expected_venue and record.get("venue", expected_venue) != expected_venue:
        return "different_conference"
    if not record.get("is_in_scope", 1):
        return str(record.get("scope_reason") or "outside_main_proceedings")
    return None


def remember_exclusion(connection: sqlite3.Connection, source: str, external_id: str,
                       reason: str, source_url: str | None = None) -> None:
    if not external_id:
        return
    connection.execute(
        """INSERT INTO ingestion_exclusions VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(source, external_id) DO UPDATE SET
            reason=excluded.reason, source_url=COALESCE(excluded.source_url, source_url),
            updated_at=excluded.updated_at""",
        (source, external_id, reason, source_url, now()),
    )


def excluded_identity(connection: sqlite3.Connection, source: str, external_id: str,
                      record: dict | None = None) -> str | None:
    identifiers = [(source, external_id)]
    record = record or {}
    doi = normalize_doi(record.get("doi"))
    url = strong_url_identity(record.get("paper_url") or record.get("document_url") or record.get("url"))
    if doi:
        identifiers.append(("doi", doi))
    if url:
        identifiers.append(("canonical_url", url))
    for provider, identity in identifiers:
        row = connection.execute(
            "SELECT reason FROM ingestion_exclusions WHERE source=? AND external_id=?",
            (provider, identity),
        ).fetchone()
        if row:
            # A previously unclassified record may acquire positive proceedings
            # evidence later. Missing source metadata must never mean withdrawal.
            if row[0] == "unclassified" and record and rejection_reason(record) is None:
                continue
            return str(row[0])
    return None


def _rows(connection: sqlite3.Connection, table: str, field: str, value: str) -> list[dict]:
    if not table_exists(connection, table):
        return []
    cursor = connection.execute(f"SELECT * FROM {table} WHERE {field}=?", (value,))
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _archive(connection: sqlite3.Connection, snapshot: dict, directory: Path | None) -> str:
    if directory is None:
        filename = connection.execute("PRAGMA database_list").fetchone()[2]
        if not filename:
            raise RuntimeError("removing an existing record requires an external archive")
        directory = Path(filename).parent / "excluded-records"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = directory / f"{snapshot['paper']['paper_id']}-{uuid.uuid4().hex}.json.gz"
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(gzip.compress(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")))
    return str(destination)


def remove_paper(connection: sqlite3.Connection, paper_id: str, reason: str,
                 *, archive_directory: Path | None = None) -> dict[str, Any] | None:
    """Archive and remove a confirmed out-of-scope item within the transaction."""
    if not connection.in_transaction:
        raise RuntimeError("paper removal requires a transaction")
    papers = _rows(connection, "papers", "paper_id", paper_id)
    if not papers:
        return None
    paper = papers[0]
    key = paper["dblp_key"]
    key_tables = ("paper_author_affiliations", "paper_authors", "abstract_attempts",
                  "affiliation_attempts", "manual_abstract_reviews")
    id_tables = ("favorites", "paper_external_ids", "paper_presentations",
                 "paper_classifications", "paper_id_aliases")
    children = {table: _rows(connection, table, "dblp_key", key) for table in key_tables}
    children.update({table: _rows(connection, table, "paper_id", paper_id) for table in id_tables})
    children["paper_merge_history"] = _rows(connection, "paper_merge_history", "keeper_id", paper_id)
    archive = _archive(connection, {"paper": paper, "children": children, "reason": reason,
                                    "removed_at": now()}, archive_directory)
    remember_exclusion(connection, "paper_id", paper_id, reason, paper.get("document_url"))
    if paper.get("dblp_record_key"):
        remember_exclusion(connection, "dblp", paper["dblp_record_key"], reason, paper.get("dblp_url"))
    for row in children["paper_external_ids"]:
        remember_exclusion(connection, row["source"], row["external_id"], reason, row["source_url"])
        connection.execute("DELETE FROM metadata_merge_reviews WHERE source=? AND external_id=?",
                           (row["source"], row["external_id"]))
    doi = normalize_doi(paper.get("doi"))
    if doi and not connection.execute(
        "SELECT 1 FROM papers WHERE LOWER(doi)=? AND paper_id<>? LIMIT 1", (doi, paper_id)
    ).fetchone():
        remember_exclusion(connection, "doi", doi, reason, paper.get("document_url"))
    for table in key_tables:
        if table_exists(connection, table):
            connection.execute(f"DELETE FROM {table} WHERE dblp_key=?", (key,))
    for table in id_tables:
        if table_exists(connection, table):
            connection.execute(f"DELETE FROM {table} WHERE paper_id=?", (paper_id,))
    connection.execute("DELETE FROM paper_merge_history WHERE keeper_id=?", (paper_id,))
    connection.execute("DELETE FROM papers WHERE paper_id=?", (paper_id,))
    return {"paper_id": paper_id, "dblp_key": key, "venue": paper["venue"],
            "year": paper["year"], "record_type": paper["record_type"],
            "reason": reason, "archive": archive,
            "favorite_count": len(children["favorites"])}
