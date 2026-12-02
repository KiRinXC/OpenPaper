from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from openpaper.abstracts import (
    SUPPORTED_SOURCES,
    ensure_abstract_schema,
    enrich_abstracts,
    enrich_title_matched_abstracts,
    export_scope_jsonl,
)
from openpaper.dblp import (
    DBLP_SPARQL_ENDPOINT,
    ensure_author_schema,
    fetch_year,
    fetch_year_authors,
    upsert_authors,
    upsert_sqlite,
)
from openpaper.official import enrich_official_scope
from openpaper.venues import Venue, load_venue_config


class PipelineError(RuntimeError):
    """Raised when a scoped dataset pipeline cannot be completed."""


def resolve_venue(config_path: Path, selector: str) -> Venue:
    _, venues = load_venue_config(config_path)
    normalized = selector.strip().casefold()
    matches = [
        venue
        for venue in venues
        if normalized
        in {
            venue.acronym.casefold(),
            venue.dblp_slug.casefold(),
            venue.name.casefold(),
        }
    ]
    if len(matches) == 1:
        return matches[0]
    choices = ", ".join(venue.acronym for venue in venues)
    if not matches:
        raise PipelineError(
            f"unknown venue {selector!r}; choose one of: {choices}"
        )
    raise PipelineError(f"ambiguous venue selector: {selector!r}")


def run_dataset_pipeline(
    *,
    config_path: Path,
    database_path: Path,
    env_path: Path,
    output_root: Path,
    venue_selector: str,
    year: int,
    sources: Sequence[str] = SUPPORTED_SOURCES,
    refresh_metadata: bool = True,
    metadata_only: bool = False,
    endpoint: str = DBLP_SPARQL_ENDPOINT,
    progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    if year < 1900 or year > 2200:
        raise PipelineError("year must be between 1900 and 2200")

    venue = resolve_venue(config_path, venue_selector)
    scope_directory = output_root / venue.dblp_slug / str(year)
    dataset_path = scope_directory / "papers.jsonl"
    missing_path = scope_directory / "missing_abstracts.jsonl"
    summary_path = scope_directory / "summary.json"

    fetched_records: int | None = None
    fetched_author_signatures: int | None = None
    if refresh_metadata:
        _progress(progress, "metadata", "fetching DBLP records")
        records = fetch_year([venue], year, endpoint=endpoint)
        fetched_records = len(records)
        metadata_report = upsert_sqlite(database_path, records)
        authors_by_paper = fetch_year_authors(
            [venue],
            year,
            endpoint=endpoint,
        )
        missing_author_papers = {
            record["dblp_key"]
            for record in records
        } - set(authors_by_paper)
        if missing_author_papers:
            raise PipelineError(
                "DBLP returned papers without author signatures: "
                f"{next(iter(sorted(missing_author_papers)))}"
            )
        upsert_authors(database_path, authors_by_paper)
        fetched_author_signatures = sum(
            len(authors)
            for authors in authors_by_paper.values()
        )
        _progress(
            progress,
            "metadata",
            (
                f"admitted {len(metadata_report.get('accepted_keys', records))} DBLP papers and "
                f"{fetched_author_signatures} author signatures"
            ),
        )
    elif not database_path.exists():
        raise PipelineError(
            f"database does not exist for local metadata mode: {database_path}"
        )

    enrichment_report: dict[str, Any] | None = None
    official_reports: list[dict[str, Any]] = []
    if not metadata_only:
        _progress(progress, "abstracts", "running configured providers")

        def abstract_progress(
            source: str,
            batch_number: int,
            total_batches: int,
            found: int,
        ) -> None:
            _progress(
                progress,
                "abstracts",
                (
                    f"{source} batch {batch_number}/{total_batches}: "
                    f"{found} found"
                ),
            )

        enrichment_report = enrich_abstracts(
            database_path,
            year=year,
            venue=venue.acronym,
            sources=sources,
            env_path=env_path,
            progress=abstract_progress,
        )
        _progress(progress, "abstracts", "running official venue providers")
        official_reports = enrich_official_scope(
            database_path,
            venue=venue.acronym,
            year=year,
            progress=lambda processed, total, found: _progress(
                progress,
                "abstracts",
                (
                    f"official pages {processed}/{total}: "
                    f"{found} found"
                ),
            ),
        )
        for report in official_reports:
            _progress(
                progress,
                "abstracts",
                (
                    f"{report['source']}: found {report['found']}, "
                    f"{report['remaining']} remaining"
                ),
            )
        _progress(
            progress,
            "abstracts",
            "running title/venue/year fallback",
        )
        title_report = enrich_title_matched_abstracts(
            database_path,
            venue=venue.acronym,
            year=year,
            env_path=env_path,
        )
        official_reports.append(title_report)
        _progress(
            progress,
            "abstracts",
            (
                "semantic_scholar_title: found "
                f"{title_report['found']}, "
                f"{title_report['remaining']} remaining"
            ),
        )

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_abstract_schema(connection)
            ensure_author_schema(connection)
        export_scope_jsonl(
            connection,
            year,
            venue.acronym,
            dataset_path,
        )
        _export_missing_abstracts(
            connection,
            year=year,
            venue=venue.acronym,
            path=missing_path,
        )
        summary = _build_pipeline_summary(
            connection,
            venue=venue,
            year=year,
            sources=sources,
            refresh_metadata=refresh_metadata,
            fetched_records=fetched_records,
            fetched_author_signatures=fetched_author_signatures,
            metadata_only=metadata_only,
            enrichment_report=enrichment_report,
            official_reports=official_reports,
            dataset_path=dataset_path,
            missing_path=missing_path,
            summary_path=summary_path,
        )
        _write_json(summary_path, summary)
    finally:
        connection.close()

    _progress(
        progress,
        "export",
        (
            f"wrote {summary['records']['total']} papers; "
            f"{summary['records']['missing_abstracts']} abstracts missing"
        ),
    )
    return summary


def _build_pipeline_summary(
    connection: sqlite3.Connection,
    *,
    venue: Venue,
    year: int,
    sources: Sequence[str],
    refresh_metadata: bool,
    fetched_records: int | None,
    fetched_author_signatures: int | None,
    metadata_only: bool,
    enrichment_report: dict[str, Any] | None,
    official_reports: list[dict[str, Any]],
    dataset_path: Path,
    missing_path: Path,
    summary_path: Path,
) -> dict[str, Any]:
    row = connection.execute(
        """
        SELECT COUNT(*) AS total,
               SUM(title IS NOT NULL AND LENGTH(TRIM(title)) > 0)
                   AS with_title,
               SUM(abstract IS NOT NULL AND LENGTH(TRIM(abstract)) > 0)
                   AS with_abstract,
               SUM(doi IS NOT NULL) AS with_doi,
               SUM(authors_json IS NOT NULL AND authors_json != '[]')
                   AS with_authors
        FROM papers
        WHERE venue = ? AND year = ? AND is_in_scope = 1
        """,
        (venue.acronym, year),
    ).fetchone()
    total = row["total"]
    with_title = row["with_title"] or 0
    with_abstract = row["with_abstract"] or 0
    with_authors = row["with_authors"] or 0

    status_counts = dict(
        connection.execute(
            """
            SELECT abstract_status, COUNT(*)
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
            GROUP BY abstract_status
            ORDER BY abstract_status
            """,
            (venue.acronym, year),
        ).fetchall()
    )
    source_counts = dict(
        connection.execute(
            """
            SELECT abstract_source, COUNT(*)
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND abstract IS NOT NULL
            GROUP BY abstract_source
            ORDER BY abstract_source
            """,
            (venue.acronym, year),
        ).fetchall()
    )
    complete = (
        total > 0
        and with_title == total
        and with_authors == total
        and with_abstract == total
    )
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "request": {
            "venue": venue.acronym,
            "venue_name": venue.name,
            "dblp_slug": venue.dblp_slug,
            "year": year,
        },
        "pipeline": {
            "metadata_refreshed": refresh_metadata,
            "dblp_records_fetched": fetched_records,
            "author_signatures_fetched": fetched_author_signatures,
            "metadata_only": metadata_only,
            "abstract_sources": list(sources) if not metadata_only else [],
        },
        "records": {
            "total": total,
            "with_title": with_title,
            "with_authors": with_authors,
            "with_doi": row["with_doi"] or 0,
            "with_abstract": with_abstract,
            "missing_titles": total - with_title,
            "missing_authors": total - with_authors,
            "missing_abstracts": total - with_abstract,
            "abstract_coverage": round(with_abstract / total, 6)
            if total
            else 0,
        },
        "abstract_status": status_counts,
        "abstract_source": source_counts,
        "complete": complete,
        "enrichment_run": enrichment_report,
        "official_enrichment_runs": official_reports,
        "outputs": {
            "dataset": dataset_path.as_posix(),
            "missing_abstracts": missing_path.as_posix(),
            "summary": summary_path.as_posix(),
        },
    }


def _export_missing_abstracts(
    connection: sqlite3.Connection,
    *,
    year: int,
    venue: str,
    path: Path,
) -> None:
    rows = connection.execute(
        """
        SELECT dblp_key, title, venue, year, publication_year, doi,
               dblp_url, document_url, abstract_status, last_error
        FROM papers
        WHERE venue = ? AND year = ? AND is_in_scope = 1
          AND abstract IS NULL
        ORDER BY dblp_key
        """,
        (venue, year),
    )
    serialized = "".join(
        json.dumps(dict(row), ensure_ascii=False, separators=(",", ":"))
        + "\n"
        for row in rows
    )
    _atomic_write_text(path, serialized)


def _progress(
    callback: Callable[[str, str], None] | None,
    stage: str,
    message: str,
) -> None:
    if callback is not None:
        callback(stage, message)


def _write_json(path: Path, value: dict[str, Any]) -> None:
    _atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
    )


def _atomic_write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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
            temporary.write(value)
            temporary_path = temporary.name
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            Path(temporary_path).unlink(missing_ok=True)
