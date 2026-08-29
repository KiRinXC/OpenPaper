from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Sequence


VISIBLE_PAPER_COLUMNS = (
    "title",
    "venue",
    "venue_name",
    "area",
    "tier",
    "year",
    "publication_year",
    "event_year",
    "doi",
    "dblp_url",
    "toc_url",
    "document_url",
    "pdf_url",
    "track",
    "publication_type",
    "is_in_scope",
    "scope_reason",
    "abstract",
    "abstract_source",
    "abstract_source_url",
    "authors_json",
    "author_names",
    "publication_status",
)


def ensure_activity_schema(connection: sqlite3.Connection) -> None:
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(papers)")
    }
    if not columns:
        raise RuntimeError("database does not contain a papers table")
    if "content_updated_at" not in columns:
        connection.execute(
            "ALTER TABLE papers ADD COLUMN content_updated_at TEXT"
        )
        columns.add("content_updated_at")

    timestamp_columns = [
        name for name in ("first_seen_at", "updated_at") if name in columns
    ]
    timestamp_expression = "COALESCE(" + ", ".join(
        [*timestamp_columns, _sqlite_now_expression()]
    ) + ")"
    connection.execute(
        f"""
        UPDATE papers
        SET content_updated_at = {timestamp_expression}
        WHERE content_updated_at IS NULL
        """
    )

    visible_columns = [
        name for name in VISIBLE_PAPER_COLUMNS if name in columns
    ]
    insert_candidates = [
        f"NEW.{name}"
        for name in ("first_seen_at", "updated_at")
        if name in columns
    ]
    insert_expression = "COALESCE(" + ", ".join(
        [*insert_candidates, _sqlite_now_expression()]
    ) + ")"
    changed_expression = " OR\n                ".join(
        f"OLD.{name} IS NOT NEW.{name}" for name in visible_columns
    )
    connection.executescript(
        f"""
        DROP TRIGGER IF EXISTS papers_activity_after_insert;
        DROP TRIGGER IF EXISTS papers_activity_after_update;

        CREATE TRIGGER papers_activity_after_insert
        AFTER INSERT ON papers
        WHEN NEW.content_updated_at IS NULL
        BEGIN
            UPDATE papers
            SET content_updated_at = {insert_expression}
            WHERE rowid = NEW.rowid;
        END;

        CREATE TRIGGER papers_activity_after_update
        AFTER UPDATE OF {', '.join(visible_columns)} ON papers
        WHEN {changed_expression}
        BEGIN
            UPDATE papers
            SET content_updated_at = {_sqlite_now_expression()}
            WHERE rowid = NEW.rowid;
        END;

        CREATE INDEX IF NOT EXISTS idx_papers_venue_activity
        ON papers (venue, content_updated_at DESC);
        """
    )


def affiliation_signature(
    connection: sqlite3.Connection,
    dblp_key: str,
) -> tuple[tuple[Any, ...], ...]:
    table_exists = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'paper_author_affiliations'
        """
    ).fetchone()
    if table_exists is None:
        return ()
    rows = connection.execute(
        """
        SELECT author_position, affiliation_position, institution_id,
               display_name, raw_affiliation, source
        FROM paper_author_affiliations
        WHERE dblp_key = ?
        ORDER BY author_position, affiliation_position,
                 institution_id, display_name, raw_affiliation, source
        """,
        (dblp_key,),
    ).fetchall()
    return tuple(tuple(row) for row in rows)


def mark_affiliation_change(
    connection: sqlite3.Connection,
    dblp_key: str,
    before: Sequence[Sequence[Any]],
    *,
    now: str | None = None,
) -> bool:
    if tuple(tuple(row) for row in before) == affiliation_signature(
        connection,
        dblp_key,
    ):
        return False
    ensure_activity_schema(connection)
    connection.execute(
        """
        UPDATE papers
        SET content_updated_at = ?
        WHERE dblp_key = ?
        """,
        (now or datetime.now(timezone.utc).isoformat(), dblp_key),
    )
    return True


def _sqlite_now_expression() -> str:
    return "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')"
