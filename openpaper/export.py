from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from openpaper.abstracts import AbstractError, ensure_abstract_schema
from openpaper.dblp import ensure_author_schema


class ExportError(RuntimeError):
    """Raised when a canonical dataset export cannot be completed."""


def export_dataset(
    database_path: Path,
    *,
    from_year: int,
    to_year: int,
    output_directory: Path,
) -> dict[str, Any]:
    if from_year > to_year:
        raise ExportError(
            "from_year must be less than or equal to to_year"
        )
    if not database_path.exists():
        raise ExportError(f"database does not exist: {database_path}")

    output_directory.mkdir(parents=True, exist_ok=True)
    papers_path = output_directory / "papers.jsonl"
    missing_path = output_directory / "missing_abstracts.jsonl"
    associated_path = output_directory / "associated_proceedings.jsonl"
    summary_path = output_directory / "summary.json"

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_abstract_schema(connection)
            ensure_author_schema(connection)
        columns = [
            row[1]
            for row in connection.execute("PRAGMA table_info(papers)")
        ]
        parameters = (from_year, to_year)
        paper_count = _write_paper_query(
            connection,
            columns=columns,
            query="""
                SELECT *
                FROM papers
                WHERE year BETWEEN ? AND ? AND is_in_scope = 1
                ORDER BY year, venue, dblp_key
            """,
            parameters=parameters,
            path=papers_path,
        )
        missing_count = _write_paper_query(
            connection,
            columns=columns,
            query="""
                SELECT *
                FROM papers
                WHERE year BETWEEN ? AND ? AND is_in_scope = 1
                  AND abstract IS NULL
                ORDER BY year, venue, dblp_key
            """,
            parameters=parameters,
            path=missing_path,
        )
        associated_count = _write_paper_query(
            connection,
            columns=columns,
            query="""
                SELECT *
                FROM papers
                WHERE year BETWEEN ? AND ? AND is_in_scope = 0
                ORDER BY year, venue, dblp_key
            """,
            parameters=parameters,
            path=associated_path,
        )
        summary = _build_export_summary(
            connection,
            from_year=from_year,
            to_year=to_year,
            paper_count=paper_count,
            missing_count=missing_count,
            associated_count=associated_count,
            papers_path=papers_path,
            missing_path=missing_path,
            associated_path=associated_path,
            summary_path=summary_path,
        )
        _write_json(summary_path, summary)
        return summary
    finally:
        connection.close()


def _write_paper_query(
    connection: sqlite3.Connection,
    *,
    columns: list[str],
    query: str,
    parameters: Iterable[Any],
    path: Path,
) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: str | None = None
    count = 0
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = temporary.name
            for row in connection.execute(query, tuple(parameters)):
                record = dict(zip(columns, row))
                authors_json = record.pop("authors_json", None)
                if authors_json is None:
                    record["authors"] = []
                else:
                    try:
                        record["authors"] = json.loads(authors_json)
                    except json.JSONDecodeError as exc:
                        raise AbstractError(
                            "invalid authors_json for "
                            f"{record['dblp_key']}"
                        ) from exc
                temporary.write(
                    json.dumps(
                        record,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                count += 1
        os.replace(temporary_path, path)
        temporary_path = None
        return count
    finally:
        if temporary_path is not None:
            Path(temporary_path).unlink(missing_ok=True)


def _build_export_summary(
    connection: sqlite3.Connection,
    *,
    from_year: int,
    to_year: int,
    paper_count: int,
    missing_count: int,
    associated_count: int,
    papers_path: Path,
    missing_path: Path,
    associated_path: Path,
    summary_path: Path,
) -> dict[str, Any]:
    parameters = (from_year, to_year)
    coverage = connection.execute(
        """
        SELECT COUNT(*) AS total,
               SUM(title IS NOT NULL AND LENGTH(TRIM(title)) > 0)
                   AS with_title,
               SUM(authors_json IS NOT NULL AND authors_json != '[]')
                   AS with_authors,
               SUM(abstract IS NOT NULL AND LENGTH(TRIM(abstract)) > 0)
                   AS with_abstract,
               SUM(doi IS NOT NULL) AS with_doi,
               SUM(pdf_url IS NOT NULL) AS with_pdf_url
        FROM papers
        WHERE year BETWEEN ? AND ? AND is_in_scope = 1
        """,
        parameters,
    ).fetchone()
    by_venue = {}
    for row in connection.execute(
        """
        SELECT venue, COUNT(*) AS total,
               SUM(abstract IS NOT NULL) AS with_abstract
        FROM papers
        WHERE year BETWEEN ? AND ? AND is_in_scope = 1
        GROUP BY venue
        ORDER BY venue
        """,
        parameters,
    ):
        by_venue[row["venue"]] = {
            "total": row["total"],
            "with_abstract": row["with_abstract"],
            "missing_abstract": (
                row["total"] - row["with_abstract"]
            ),
            "abstract_coverage": round(
                row["with_abstract"] / row["total"],
                6,
            ),
        }
    by_year = {}
    for row in connection.execute(
        """
        SELECT year, COUNT(*) AS total,
               SUM(abstract IS NOT NULL) AS with_abstract
        FROM papers
        WHERE year BETWEEN ? AND ? AND is_in_scope = 1
        GROUP BY year
        ORDER BY year
        """,
        parameters,
    ):
        by_year[str(row["year"])] = {
            "total": row["total"],
            "with_abstract": row["with_abstract"],
            "missing_abstract": (
                row["total"] - row["with_abstract"]
            ),
        }
    abstract_sources = {
        (row["abstract_source"] or "missing"): row["count"]
        for row in connection.execute(
            """
            SELECT abstract_source, COUNT(*) AS count
            FROM papers
            WHERE year BETWEEN ? AND ? AND is_in_scope = 1
            GROUP BY abstract_source
            ORDER BY abstract_source
            """,
            parameters,
        )
    }
    excluded_by_scope_reason = {
        row["scope_reason"]: row["count"]
        for row in connection.execute(
            """
            SELECT scope_reason, COUNT(*) AS count
            FROM papers
            WHERE year BETWEEN ? AND ? AND is_in_scope = 0
            GROUP BY scope_reason
            ORDER BY scope_reason
            """,
            parameters,
        )
    }
    total = coverage["total"] or 0
    with_abstract = coverage["with_abstract"] or 0
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": {
            "from_year": from_year,
            "to_year": to_year,
            "main_proceedings_only": True,
        },
        "records": {
            "total": total,
            "with_title": coverage["with_title"] or 0,
            "with_authors": coverage["with_authors"] or 0,
            "with_abstract": with_abstract,
            "missing_abstract": missing_count,
            "with_doi": coverage["with_doi"] or 0,
            "with_pdf_url": coverage["with_pdf_url"] or 0,
            "excluded_non_main": associated_count,
            "associated_proceedings_excluded": associated_count,
            "abstract_coverage": (
                round(with_abstract / total, 6) if total else 0
            ),
        },
        "excluded_by_scope_reason": excluded_by_scope_reason,
        "abstract_source": abstract_sources,
        "by_venue": by_venue,
        "by_year": by_year,
        "outputs": {
            "papers": papers_path.as_posix(),
            "missing_abstracts": missing_path.as_posix(),
            "associated_proceedings": associated_path.as_posix(),
            "summary": summary_path.as_posix(),
        },
        "verified_counts": {
            "papers_jsonl": paper_count,
            "missing_abstracts_jsonl": missing_count,
            "associated_proceedings_jsonl": associated_count,
        },
    }


def _write_json(path: Path, value: dict[str, Any]) -> None:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(serialized)
            temporary_path = temporary.name
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            Path(temporary_path).unlink(missing_ok=True)
