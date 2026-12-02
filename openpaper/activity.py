from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta, timezone
from typing import Any, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ActivityError(RuntimeError):
    """Raised when meaningful activity cannot be evaluated safely."""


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
    "record_type",
    "bibliographic_year",
    "publication_venue",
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
    timestamp_expression = _coalesce_expression(
        [*timestamp_columns, _sqlite_now_expression()]
    )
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
    insert_expression = _coalesce_expression(
        [*insert_candidates, _sqlite_now_expression()]
    )
    changed_expression = " OR\n                ".join(
        f"OLD.{name} IS NOT NEW.{name}" for name in visible_columns
    )
    activity_index = (
        "CREATE INDEX IF NOT EXISTS idx_papers_venue_activity "
        "ON papers (venue, content_updated_at DESC);"
        if "venue" in columns
        else ""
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

        {activity_index}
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
    # Batch writers initialize the schema before entering their transaction.
    # Reinitializing here scans all papers and executescript commits mid-batch.
    connection.execute(
        """
        UPDATE papers
        SET content_updated_at = ?
        WHERE dblp_key = ?
        """,
        (now or datetime.now(timezone.utc).isoformat(), dblp_key),
    )
    return True


def local_day_utc_bounds(
    connection: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> tuple[str, str]:
    timezone_name = _configured_timezone(connection)
    try:
        local_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ActivityError(f"unknown timezone: {timezone_name}") from exc
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local_current = current.astimezone(local_timezone)
    local_start = datetime.combine(
        local_current.date(),
        time.min,
        tzinfo=local_timezone,
    )
    local_end = local_start + timedelta(days=1)
    return (
        local_start.astimezone(timezone.utc).isoformat(),
        local_end.astimezone(timezone.utc).isoformat(),
    )


def _configured_timezone(connection: sqlite3.Connection) -> str:
    table_exists = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'system_settings'
        """
    ).fetchone()
    if table_exists is None:
        return "Asia/Shanghai"
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(system_settings)")
    }
    if "timezone" not in columns:
        return "Asia/Shanghai"
    row = connection.execute(
        "SELECT timezone FROM system_settings WHERE settings_id = 1"
    ).fetchone()
    if row is None or not str(row[0] or "").strip():
        return "Asia/Shanghai"
    return str(row[0]).strip()


def _sqlite_now_expression() -> str:
    return "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')"


def _coalesce_expression(values: Sequence[str]) -> str:
    if len(values) == 1:
        return values[0]
    return "COALESCE(" + ", ".join(values) + ")"
