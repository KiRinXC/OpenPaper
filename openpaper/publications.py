from __future__ import annotations

import gzip
import hashlib
import html
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from collections import Counter
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from openpaper.abstracts import normalize_doi, normalize_title
from openpaper.activity import affiliation_signature, mark_affiliation_change
from openpaper.text import normalize_abstract_text
from openpaper.venues import PrepublicationSource, Venue, load_venue_config
from openpaper.catalog import (
    add_alias, annotation_values, classified_record, ensure_catalog_schema,
    infer_type, register_presentation, register_strong_url, resolve_paper_id,
    set_classification, strong_url_identity, title_identity, person_identity,
)
from openpaper.admission import excluded_identity, rejection_reason, remember_exclusion, remove_paper


USER_AGENT = "OpenPaper/0.2 (official prepublication metadata collection)"
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
PLACEHOLDER_TITLE_PATTERN = re.compile(
    r"(?:paper\s+)?title\s+(?:is\s+)?(?:under\s+embargo|withheld|tbd)"
    r"|^under\s+embargo$|^to\s+be\s+announced$",
    flags=re.IGNORECASE,
)
_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class PublicationSourceError(RuntimeError):
    """Raised when source-neutral publication ingestion cannot proceed."""


class PublicationSourceBlockedError(PublicationSourceError):
    """Raised when a source returns an anti-bot or browser challenge."""


class PublicationSourceTransportError(PublicationSourceError):
    """Raised when a source connection fails before a response is read."""


def stable_paper_id(source: str, external_id: str) -> str:
    identity = f"{source.strip().casefold()}:{external_id.strip()}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"op_{digest}"


def ensure_publication_schema(connection: sqlite3.Connection) -> None:
    columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(papers)")
    }
    if not columns:
        raise PublicationSourceError(
            "database does not contain a papers table"
        )
    additions = {
        "paper_id": "TEXT",
        "dblp_record_key": "TEXT",
        "publication_status": (
            "TEXT NOT NULL DEFAULT 'published'"
        ),
        "first_seen_at": "TEXT",
        "last_seen_at": "TEXT",
    }
    for name, declaration in additions.items():
        if name not in columns:
            connection.execute(
                f"ALTER TABLE papers ADD COLUMN {name} {declaration}"
            )

    schema_sql = """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_papers_paper_id
            ON papers (paper_id)
            WHERE paper_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_papers_dblp_record_key
            ON papers (dblp_record_key)
            WHERE dblp_record_key IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_papers_publication_status
            ON papers (publication_status, venue, year);

        CREATE TABLE IF NOT EXISTS paper_external_ids (
            paper_id TEXT NOT NULL,
            source TEXT NOT NULL,
            external_id TEXT NOT NULL,
            source_url TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            PRIMARY KEY (source, external_id),
            UNIQUE (paper_id, source, external_id)
        );

        CREATE INDEX IF NOT EXISTS idx_paper_external_ids_paper
            ON paper_external_ids (paper_id, source);

        CREATE TABLE IF NOT EXISTS metadata_merge_reviews (
            review_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            external_id TEXT NOT NULL,
            venue TEXT NOT NULL,
            year INTEGER NOT NULL,
            title TEXT NOT NULL,
            candidate_keys_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            UNIQUE (source, external_id, status)
        );
        """
    for statement in schema_sql.split(";"):
        if statement.strip():
            connection.execute(statement)

    now = _now()
    missing_ids = connection.execute(
        """
        SELECT dblp_key
        FROM papers
        WHERE paper_id IS NULL OR LENGTH(TRIM(paper_id)) = 0
        """
    ).fetchall()
    if missing_ids:
        connection.executemany(
            """
            UPDATE papers
            SET paper_id = ?
            WHERE dblp_key = ?
            """,
            [
                (
                    stable_paper_id("dblp", str(row[0])),
                    str(row[0]),
                )
                for row in missing_ids
            ],
        )
    connection.execute(
        """
        UPDATE papers
        SET dblp_record_key = dblp_key
        WHERE dblp_record_key IS NULL
          AND metadata_source = 'dblp'
          AND dblp_key NOT LIKE 'local/%'
        """
    )
    connection.execute(
        """
        UPDATE papers
        SET first_seen_at = COALESCE(first_seen_at, updated_at, ?),
            last_seen_at = COALESCE(last_seen_at, updated_at, ?)
        WHERE first_seen_at IS NULL OR last_seen_at IS NULL
        """,
        (now, now),
    )
    ensure_catalog_schema(connection)
    connection.execute(
        """
        INSERT OR IGNORE INTO paper_external_ids (
            paper_id, source, external_id, source_url,
            first_seen_at, last_seen_at
        )
        SELECT paper_id, 'dblp', dblp_record_key, NULLIF(dblp_url, ''),
               COALESCE(first_seen_at, ?), COALESCE(last_seen_at, ?)
        FROM papers
        WHERE paper_id IS NOT NULL AND dblp_record_key IS NOT NULL
        """,
        (now, now),
    )


def prepare_dblp_records(
    connection: sqlite3.Connection,
    records: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve DBLP rows against provisional papers before SQL upsert."""
    ensure_publication_schema(connection)
    prepared: list[dict[str, Any]] = []
    inserted: list[str] = []
    updated: list[str] = []
    reconciled: list[dict[str, str]] = []
    rejected: list[str] = []
    now = _now()

    for original in records:
        record = dict(original)
        dblp_key = str(record["dblp_key"])
        canonical_id = resolve_paper_id(connection, dblp_key)
        candidate_record = classified_record(connection, {
            **record, "paper_id": canonical_id or stable_paper_id("dblp", dblp_key),
            "dblp_record_key": dblp_key,
        })
        reason = excluded_identity(connection, "dblp", dblp_key, candidate_record) or rejection_reason(candidate_record, expected_venue=str(original["venue"]))
        if reason:
            remember_exclusion(connection, "dblp", dblp_key, reason, record.get("dblp_url"))
            if canonical_id:
                stored_key = connection.execute("SELECT dblp_key FROM papers WHERE paper_id=?", (canonical_id,)).fetchone()[0]
                if stored_key == dblp_key:
                    remove_paper(connection, canonical_id, reason)
            rejected.append(dblp_key)
            continue
        if canonical_id:
            canonical = connection.execute("SELECT dblp_key FROM papers WHERE paper_id=?", (canonical_id,)).fetchone()
            if canonical[0] != dblp_key:
                # Replaying an obsolete DBLP key must not restore the donor row.
                continue
        existing = connection.execute(
            """
            SELECT dblp_key, paper_id
            FROM papers
            WHERE dblp_key = ? OR dblp_record_key = ?
            """,
            (dblp_key, dblp_key),
        ).fetchall()
        if len(existing) > 1:
            raise PublicationSourceError(
                f"DBLP key resolves to multiple papers: {dblp_key}"
            )

        if existing:
            storage_key = str(existing[0][0])
            paper_id = str(existing[0][1])
            if storage_key != dblp_key:
                _rekey_paper(connection, storage_key, dblp_key)
                reconciled.append(
                    {
                        "from_key": storage_key,
                        "dblp_key": dblp_key,
                        "paper_id": paper_id,
                    }
                )
            else:
                updated.append(dblp_key)
        else:
            candidates = _identity_candidates(
                connection,
                venue=str(record["venue"]),
                year=int(record["year"]),
                title=str(record["title"]),
                doi=record.get("doi"),
                provisional_only=True,
                url=record.get("document_url"),
            )
            if not candidates:
                suspected = _possible_title_variants(connection, venue=record["venue"], year=int(record["year"]), title=record["title"])
                if suspected:
                    _record_merge_review(connection, source="dblp", external_id=dblp_key, venue=record["venue"], year=int(record["year"]), title=record["title"], candidate_keys=suspected, reason="possible title revision; requires identity review")
                    continue
            if len(candidates) == 1:
                storage_key = str(candidates[0]["dblp_key"])
                paper_id = str(candidates[0]["paper_id"])
                if candidates[0]["dblp_record_key"]:
                    add_alias(connection, dblp_key, paper_id, "same publication identity")
                    _upsert_external_identity(connection, paper_id=paper_id, source="dblp", external_id=dblp_key, source_url=record.get("dblp_url"), now=now)
                    register_presentation(connection, paper_id=paper_id, venue=record["venue"], event_year=int(record["year"]), record_type=infer_type(record["title"]), source="dblp", external_id=dblp_key, source_url=record.get("dblp_url"), title=record["title"])
                    continue
                _rekey_paper(connection, storage_key, dblp_key)
                reconciled.append(
                    {
                        "from_key": storage_key,
                        "dblp_key": dblp_key,
                        "paper_id": paper_id,
                    }
                )
            elif len(candidates) > 1:
                _record_merge_review(
                    connection,
                    source="dblp",
                    external_id=dblp_key,
                    venue=str(record["venue"]),
                    year=int(record["year"]),
                    title=str(record["title"]),
                    candidate_keys=[
                        str(candidate["dblp_key"])
                        for candidate in candidates
                    ],
                    reason="multiple provisional identity candidates",
                )
                continue
            else:
                paper_id = stable_paper_id("dblp", dblp_key)
                inserted.append(dblp_key)

        record.update(
            {
                "paper_id": paper_id,
                "dblp_record_key": dblp_key,
                "publication_status": "published",
                "first_seen_at": now,
                "last_seen_at": now,
            }
        )
        prepared.append(classified_record(connection, record))

    return prepared, {
        "inserted_keys": inserted,
        "updated_keys": updated,
        "reconciled": reconciled,
        "rejected_keys": rejected,
        "accepted_keys": [record["dblp_key"] for record in prepared],
    }


def finalize_dblp_records(
    connection: sqlite3.Connection,
    records: Sequence[dict[str, Any]],
) -> None:
    now = _now()
    connection.executemany(
        """
        INSERT INTO paper_external_ids (
            paper_id, source, external_id, source_url,
            first_seen_at, last_seen_at
        ) VALUES (?, 'dblp', ?, ?, ?, ?)
        ON CONFLICT(source, external_id) DO UPDATE SET
            paper_id = excluded.paper_id,
            source_url = COALESCE(excluded.source_url, source_url),
            last_seen_at = excluded.last_seen_at
        """,
        [
            (
                record["paper_id"],
                record["dblp_key"],
                record.get("dblp_url"),
                record["first_seen_at"],
                now,
            )
            for record in records
        ],
    )
    for record in records:
        register_strong_url(connection, record["paper_id"], record.get("document_url"))
        register_presentation(connection, paper_id=record["paper_id"], venue=record["venue"], event_year=int(record.get("event_year") or record["year"]), record_type=record["record_type"], source="dblp", external_id=record["dblp_key"], source_url=record.get("dblp_url"), title=record["title"])


def sync_prepublication_sources(
    database_path: Path,
    config_path: Path,
    *,
    year: int,
    venues: Sequence[Venue] | None = None,
    progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    _, configured = load_venue_config(config_path)
    selected = list(venues) if venues is not None else configured
    reports: list[dict[str, Any]] = []
    for venue in selected:
        for source in venue.prepublication_sources:
            if not source.supports_year(year):
                continue
            if progress is not None:
                progress(
                    venue.acronym,
                    f"fetching {source.source_id} prepublication records",
                )
            try:
                reports.append(
                    _sync_one_source(
                        database_path,
                        venue=venue,
                        year=year,
                        source=source,
                    )
                )
            except PublicationSourceError as exc:
                reports.append(
                    {
                        "venue": venue.acronym,
                        "source": source.source_id,
                        "adapter": source.adapter,
                        "year": year,
                        "fetched": 0,
                        "inserted": 0,
                        "updated": 0,
                        "matched_published": 0,
                        "review": 0,
                        "skipped": 0,
                        "keys": [],
                        "inserted_keys": [],
                        "errors": [
                            {
                                "url": ", ".join(
                                    source.render_urls(year)
                                ),
                                "error": str(exc),
                            }
                        ],
                        "warnings": [],
                    }
                )
    blocked = [
        error
        for report in reports
        for error in report["errors"]
        if error.get("kind") == "blocked"
    ]
    not_available = [
        error
        for report in reports
        for error in report["errors"]
        if error.get("kind") == "not_available"
    ]
    return {
        "year": year,
        "runs": reports,
        "fetched": sum(report["fetched"] for report in reports),
        "inserted": sum(report["inserted"] for report in reports),
        "updated": sum(report["updated"] for report in reports),
        "matched_published": sum(
            report["matched_published"] for report in reports
        ),
        "skipped": sum(report["skipped"] for report in reports),
        "rejected": sum(report.get("rejected", 0) for report in reports),
        "errors": [
            error
            for report in reports
            for error in report["errors"]
            if error.get("kind") != "not_available"
        ],
        "warnings": blocked,
        "not_available": not_available,
    }


def ingest_prepublication_records(
    database_path: Path,
    *,
    venue: Venue,
    year: int,
    source: str,
    records: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_publication_schema(connection)
            from openpaper.abstracts import ensure_abstract_schema
            from openpaper.affiliations import ensure_affiliation_schema

            ensure_abstract_schema(connection)
            ensure_affiliation_schema(connection)

        counts: Counter[str] = Counter()
        storage_keys: list[str] = []
        inserted_keys: list[str] = []
        with connection:
            for raw_record in records:
                result = _ingest_one_prepublication(
                    connection,
                    venue=venue,
                    year=year,
                    source=source,
                    record=raw_record,
                )
                counts[result["status"]] += 1
                if result.get("dblp_key"):
                    storage_keys.append(str(result["dblp_key"]))
                    if result["status"] == "inserted":
                        inserted_keys.append(str(result["dblp_key"]))
        return {
            "fetched": len(records),
            "inserted": counts["inserted"],
            "updated": counts["updated"],
            "matched_published": counts["matched_published"],
            "review": counts["review"],
            "skipped": counts["skipped"],
            "rejected": counts["rejected"],
            "keys": storage_keys,
            "inserted_keys": inserted_keys,
        }
    finally:
        connection.close()


def fetch_usenix_accepted_records(
    source: PrepublicationSource,
    *,
    year: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    records: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    for url in source.render_urls(year):
        try:
            text = _request_text(url)
        except PublicationSourceError as exc:
            errors.append(_source_error(url, exc))
            continue
        parsed = parse_usenix_accepted_papers(
            text,
            base_url=url,
            year=year,
        )
        for record in parsed:
            records[str(record["source_id"])] = record
    return list(records.values()), errors


def fetch_proceedings_index_records(
    source: PrepublicationSource,
    *,
    year: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    records: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    for url in source.render_urls(year):
        try:
            text = _request_text(url)
        except PublicationSourceError as exc:
            errors.append(_source_error(url, exc))
            continue
        parsed = parse_proceedings_index(
            text,
            base_url=url,
            year=year,
        )
        if not parsed:
            errors.append(
                {
                    "url": url,
                    "error": (
                        "official proceedings index returned no paper "
                        "records"
                    ),
                }
            )
        for record in parsed:
            records[str(record["source_id"])] = record
    return list(records.values()), errors


def parse_proceedings_index(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    parser = _ProceedingsIndexParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.records


def fetch_pmlr_icml_prepublication_records(
    source: PrepublicationSource,
    *,
    year: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    from openpaper.official import (
        OfficialSourceError,
        fetch_pmlr_volume_records,
    )

    records: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    volume_pattern = re.compile(
        rf"<li[^>]*>\s*<a[^>]+href=[\"']v(?P<volume>\d+)"
        rf"[\"'][^>]*>.*?</a>\s*Proceedings\s+of\s+(?:the\s+)?"
        rf"(?:\d+(?:st|nd|rd|th)\s+)?(?:International\s+Conference\s+"
        rf"on\s+Machine\s+Learning|ICML)\s+{year}\s*</li>",
        flags=re.IGNORECASE | re.DOTALL,
    )
    volumes: set[int] = set()
    for url in source.render_urls(year):
        try:
            text = _request_text(url)
        except PublicationSourceError as exc:
            errors.append(_source_error(url, exc))
            continue
        volumes.update(
            int(match.group("volume"))
            for match in volume_pattern.finditer(text)
        )
    if not volumes and not errors:
        errors.append(
            {
                "url": source.render_urls(year)[0],
                "error": f"PMLR has not published an ICML {year} volume",
            }
        )
    for volume in sorted(volumes):
        try:
            fetched = fetch_pmlr_volume_records(volume, year=year)
        except OfficialSourceError as exc:
            errors.append(
                {
                    "url": f"https://proceedings.mlr.press/v{volume}/",
                    "error": str(exc),
                }
            )
            continue
        for record in fetched:
            records[str(record["source_id"])] = record
    return list(records.values()), errors


def fetch_aaai_ojs_records(
    source: PrepublicationSource,
    *,
    year: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    records: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    issue_urls: dict[str, str] = {}
    for url in source.render_urls(year):
        try:
            text = _request_text(url)
        except PublicationSourceError as exc:
            errors.append(_source_error(url, exc))
            continue
        issue_urls.update(
            parse_aaai_issue_links(
                text,
                base_url=url,
                year=year,
            )
        )
    if not issue_urls and not errors:
        errors.append(
            {
                "url": source.render_urls(year)[0],
                "error": (
                    f"AAAI OJS has not published AAAI-{year % 100:02d} "
                    "Technical Tracks"
                ),
            }
        )
    for issue_url, track in issue_urls.items():
        try:
            text = _request_text(issue_url)
        except PublicationSourceError as exc:
            errors.append(_source_error(issue_url, exc))
            continue
        for record in parse_ojs_issue(
            text,
            base_url=issue_url,
            year=year,
            track=track,
        ):
            records[str(record["source_id"])] = record
    return list(records.values()), errors


def parse_aaai_issue_links(
    text: str,
    *,
    base_url: str,
    year: int,
) -> dict[str, str]:
    parser = _AaaiIssueLinkParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.issue_urls


def parse_ojs_issue(
    text: str,
    *,
    base_url: str,
    year: int,
    track: str | None = None,
) -> list[dict[str, Any]]:
    parser = _OjsIssueParser(
        base_url=base_url,
        year=year,
        track=track,
    )
    parser.feed(text)
    parser.close()
    return parser.records


def fetch_simple_page_records(
    source: PrepublicationSource,
    *,
    year: int,
    parser: Callable[..., list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    records: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    for url in source.render_urls(year):
        try:
            text = _request_text(url)
            if _is_anti_bot_challenge(text):
                raise PublicationSourceBlockedError(
                    "source returned an anti-bot challenge"
                )
        except PublicationSourceBlockedError as exc:
            fallback = _request_text_via_reader(url)
            if fallback is None:
                errors.append(
                    {"url": url, "error": str(exc), "kind": "blocked"}
                )
                continue
            text = fallback
        except PublicationSourceTransportError as exc:
            fallback = _request_text_via_reader(url)
            if fallback is None:
                errors.append(_source_error(url, exc))
                continue
            text = fallback
        except PublicationSourceError as exc:
            errors.append(_source_error(url, exc))
            continue
        year_error = _source_year_error(
            source,
            text,
            expected_year=year,
        )
        if year_error is not None:
            errors.append(
                {
                    "url": url,
                    "error": year_error,
                    "kind": (
                        "not_available"
                        if source.source_id == "micro_program"
                        else "wrong_year"
                    ),
                }
            )
            continue
        try:
            parsed = parser(text, base_url=url, year=year)
        except PublicationSourceError as exc:
            errors.append(_source_error(url, exc))
            continue
        if not parsed:
            errors.append(
                {
                    "url": url,
                    "error": "official page returned no paper records",
                }
            )
        for record in parsed:
            records[str(record["source_id"])] = record
    return list(records.values()), errors


def parse_ieee_sp_accepted_papers(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    parser = _IeeeSpAcceptedParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.records


def parse_ccs_accepted_papers(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PublicationSourceError(
            f"CCS accepted-papers JSON is invalid: {base_url}"
        ) from exc
    if not isinstance(payload, dict):
        raise PublicationSourceError(
            f"CCS accepted-papers JSON has an invalid root: {base_url}"
        )
    records: dict[str, dict[str, Any]] = {}
    for cycle_key, cycle_name in (
        ("firstCycle", "First Cycle"),
        ("secondCycle", "Second Cycle"),
    ):
        values = payload.get(cycle_key, [])
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, dict):
                continue
            title = re.sub(
                r"^\s*\(#\d+\)\s*",
                "",
                str(value.get("title") or ""),
            ).strip()
            url = str(value.get("url") or "").strip() or base_url
            if not title:
                continue
            doi_match = re.search(
                r"(?:^|/)(10\.\d{4,9}/[^?#\s]+)",
                url,
                flags=re.IGNORECASE,
            )
            doi = normalize_doi(
                doi_match.group(1) if doi_match else None
            )
            source_id = doi or urllib.parse.urlsplit(url).path.strip("/")
            if not source_id:
                source_id = _title_source_id(year, title)
            authors = []
            raw_authors = value.get("authors")
            if isinstance(raw_authors, list):
                for author in raw_authors:
                    if not isinstance(author, dict):
                        continue
                    name = " ".join(
                        str(author.get("name") or "").split()
                    )
                    affiliation = " ".join(
                        str(author.get("affiliation") or "").split()
                    )
                    if name:
                        authors.append(
                            {
                                "name": name,
                                "affiliations": (
                                    [affiliation] if affiliation else []
                                ),
                            }
                        )
            records[source_id] = {
                "source_id": source_id,
                "title": title,
                "authors": authors,
                "year": year,
                "url": url,
                "doi": doi,
                "track": cycle_name,
            }
    return list(records.values())


def parse_ccs_accepted_papers_html(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    parser = _CcsAcceptedPapersHtmlParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.records


def fetch_icml_schedule_records(
    source: PrepublicationSource,
    *,
    year: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    urls = source.render_urls(year)
    if len(urls) < 2:
        raise PublicationSourceError(
            "ICML schedule source requires schedule and abstract URLs"
        )
    errors: list[dict[str, str]] = []
    try:
        schedule_text = _request_text(urls[0])
    except PublicationSourceError as exc:
        return [], [_source_error(urls[0], exc)]
    try:
        abstracts_text = _request_text(urls[1])
    except PublicationSourceError as exc:
        errors.append(_source_error(urls[1], exc))
        abstracts_text = "{}"
    try:
        records = parse_icml_schedule(
            schedule_text,
            abstracts_text,
            base_url=urls[0],
            year=year,
        )
    except PublicationSourceError as exc:
        return [], [_source_error(urls[0], exc)]
    if not records and not errors:
        errors.append(
            {"url": urls[0], "error": "ICML schedule returned no papers"}
        )
    records, type_errors = enrich_miniconf_records(records, conference="icml", year=year)
    return records, errors + type_errors


def parse_icml_schedule(
    schedule_text: str,
    abstracts_text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    try:
        abstracts = json.loads(abstracts_text or "{}")
    except json.JSONDecodeError as exc:
        raise PublicationSourceError(
            "ICML abstracts JSON is invalid"
        ) from exc
    if not isinstance(abstracts, dict):
        raise PublicationSourceError("ICML abstracts JSON has an invalid root")
    parser = _IcmlScheduleParser(year=year)
    parser.feed(schedule_text)
    parser.close()
    records = []
    for card in parser.cards:
        source_id = card["source_id"]
        record = {
            "source_id": source_id,
            "title": card["title"],
            "authors": [
                {"name": name, "affiliations": []}
                for name in _split_icml_authors(card["authors"])
            ],
            "abstract": normalize_abstract_text(abstracts.get(source_id)),
            "year": year,
            "url": f"https://icml.cc/virtual/{year}/poster/{source_id}",
            "track": card["track"],
        }
        records.append(record)
    return records


def fetch_neurips_schedule_records(
    source: PrepublicationSource,
    *,
    year: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], str]:
    urls = source.render_urls(year)
    if not urls:
        raise PublicationSourceError(
            "NeurIPS schedule source requires an accepted-paper URL"
        )
    url = urls[0]
    try:
        schedule_text = _request_text(url)
    except PublicationSourceError as exc:
        return [], [_source_error(url, exc)], "error"

    records = parse_neurips_schedule(schedule_text, year=year)
    if records:
        records, errors = enrich_miniconf_records(records, conference="neurips", year=year)
        return records, errors, "available"

    if re.search(
        r"\bid\s*=\s*[\"']maincard_",
        schedule_text,
        flags=re.IGNORECASE,
    ):
        return (
            [],
            [
                {
                    "url": url,
                    "error": (
                        "NeurIPS schedule cards were present but could not "
                        "parse any paper records"
                    ),
                }
            ],
            "error",
        )

    visible_text = " ".join(
        re.sub(r"<[^>]+>", " ", html.unescape(schedule_text)).split()
    ).casefold()
    if "neurips" in visible_text and "accepted papers" in visible_text:
        return [], [], "not_available"

    return (
        [],
        [
            {
                "url": url,
                "error": "NeurIPS accepted-paper page was not recognized",
            }
        ],
        "error",
    )


def parse_neurips_schedule(
    schedule_text: str,
    *,
    year: int,
) -> list[dict[str, Any]]:
    parser = _IcmlScheduleParser(year=year)
    parser.feed(schedule_text)
    parser.close()
    return [
        {
            "source_id": card["source_id"],
            "title": card["title"],
            "authors": [
                {"name": name, "affiliations": []}
                for name in _split_icml_authors(card["authors"])
            ],
            "year": year,
            "url": (
                f"https://neurips.cc/virtual/{year}/poster/"
                f"{card['source_id']}"
            ),
            "track": card["track"],
        }
        for card in parser.cards
    ]


def miniconf_classification(event: dict[str, Any]) -> dict[str, Any]:
    """Classify using the official submission group, never the Poster label."""
    group = str(event.get("sourceurl") or "").casefold()
    result: dict[str, Any] = {"record_type": "unclassified", "track": event.get("sourceurl")}
    if "position_paper" in group:
        result["record_type"] = "position"
    elif "tmlr" in group or "jmlr" in group or "ann-stats" in group or "posters_aos" in group:
        result.update(record_type="journal_presentation", publication_venue="TMLR" if "tmlr" in group else "JMLR" if "jmlr" in group else "Annals of Statistics")
    elif re.search(r"/(?:conference|evaluations_and_datasets_track|datasets_and_benchmarks_track)(?:$|[&#])", group):
        result["record_type"] = "research"
    return result


def enrich_miniconf_records(records: list[dict[str, Any]], *, conference: str, year: int) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    url = f"https://{conference}.cc/static/virtual/data/{conference}-{year}-orals-posters.json"
    try:
        payload = json.loads(_request_text(url))
        events = {str(e["id"]): e for e in payload["results"] if isinstance(e, dict) and "id" in e}
    except (PublicationSourceError, ValueError, KeyError, TypeError) as exc:
        return [{**r, "record_type":"unclassified"} for r in records], [{"url":url,"error":f"track metadata unavailable: {exc}"}]
    enriched = []
    for record in records:
        event = events.get(str(record["source_id"]), {})
        # Speaker-profile institutions are not verified paper affiliations.
        enriched.append({**record, **miniconf_classification(event), "classification_url":url, "paper_url":event.get("paper_url")})
    return enriched, []


def parse_ndss_accepted_papers(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    parser = _NdssAcceptedParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.records


def parse_architecture_program(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    parser = _ArchitectureProgramParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.records


def parse_researchr_main_track(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    parser = _ResearchrMainTrackParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.records


def parse_usenix_accepted_papers(
    text: str,
    *,
    base_url: str,
    year: int,
) -> list[dict[str, Any]]:
    parser = _UsenixAcceptedPapersParser(base_url=base_url, year=year)
    parser.feed(text)
    parser.close()
    return parser.records


def _sync_one_source(
    database_path: Path,
    *,
    venue: Venue,
    year: int,
    source: PrepublicationSource,
) -> dict[str, Any]:
    simple_adapters: dict[
        str,
        Callable[..., list[dict[str, Any]]],
    ] = {
        "ccs_accepted_papers_html": parse_ccs_accepted_papers_html,
        "ieee_sp_accepted_papers": parse_ieee_sp_accepted_papers,
        "ccs_accepted_papers": parse_ccs_accepted_papers,
        "ndss_accepted_papers": parse_ndss_accepted_papers,
        "architecture_program": parse_architecture_program,
        "researchr_main_track": parse_researchr_main_track,
    }
    source_status = "available"
    if source.adapter == "neurips_schedule":
        records, errors, source_status = fetch_neurips_schedule_records(
            source,
            year=year,
        )
    elif source.adapter == "icml_schedule":
        records, errors = fetch_icml_schedule_records(
            source,
            year=year,
        )
    elif source.adapter == "usenix_accepted_papers":
        records, errors = fetch_usenix_accepted_records(
            source,
            year=year,
        )
    elif source.adapter == "proceedings_index":
        records, errors = fetch_proceedings_index_records(
            source,
            year=year,
        )
    elif source.adapter == "pmlr_icml":
        records, errors = fetch_pmlr_icml_prepublication_records(
            source,
            year=year,
        )
    elif source.adapter == "aaai_ojs":
        records, errors = fetch_aaai_ojs_records(
            source,
            year=year,
        )
    elif source.adapter in simple_adapters:
        records, errors = fetch_simple_page_records(
            source,
            year=year,
            parser=simple_adapters[source.adapter],
        )
    else:
        raise PublicationSourceError(
            f"unsupported prepublication adapter: {source.adapter}"
        )
    report = ingest_prepublication_records(
        database_path,
        venue=venue,
        year=year,
        source=source.source_id,
        records=records,
    )
    return {
        "venue": venue.acronym,
        "source": source.source_id,
        "adapter": source.adapter,
        "year": year,
        "source_status": source_status,
        **report,
        "errors": errors,
    }


def _ingest_one_prepublication(
    connection: sqlite3.Connection,
    *,
    venue: Venue,
    year: int,
    source: str,
    record: dict[str, Any],
) -> dict[str, str]:
    source_id = str(record.get("source_id") or "").strip()
    title = html.unescape(str(record.get("title") or "")).strip()
    if (
        not source_id
        or not title
        or PLACEHOLDER_TITLE_PATTERN.search(title)
    ):
        return {"status": "skipped"}
    source_url = str(record.get("url") or "").strip() or None
    doi = normalize_doi(record.get("doi"))
    try:
        record_year = int(record.get("year") or year)
    except (TypeError, ValueError) as exc:
        raise PublicationSourceError(
            f"invalid publication year for {source}:{source_id}"
        ) from exc
    if record_year < 1900 or record_year > 2200:
        raise PublicationSourceError(
            f"invalid publication year for {source}:{source_id}"
        )
    now = _now()

    external_match = connection.execute(
        """
        SELECT p.*
        FROM paper_external_ids AS e
        JOIN papers AS p ON p.paper_id = e.paper_id
        WHERE e.source = ? AND e.external_id = ?
        """,
        (source, source_id),
    ).fetchall()
    if len(external_match) > 1:
        raise PublicationSourceError(
            f"external identity resolves to multiple papers: "
            f"{source}:{source_id}"
        )
    kind = record.get("record_type") or infer_type(title, record.get("track"))
    admission_record = {**record, "title": title, "record_type": kind,
                        "venue": record.get("venue") or venue.acronym}
    reason = excluded_identity(connection, source, source_id, admission_record) or rejection_reason(admission_record, expected_venue=venue.acronym)
    if reason:
        # An incomplete schedule update cannot demote a previously verified paper.
        if reason != "unclassified" or not external_match:
            remember_exclusion(connection, source, source_id, reason, source_url)
            # Known primary-source corrections also remove wrongly admitted DBLP
            # rows. A journal appearance cannot delete a different published work.
            matches = external_match
            if not matches and doi:
                matches = connection.execute("SELECT * FROM papers WHERE LOWER(doi)=?", (doi,)).fetchall()
            identity = strong_url_identity(record.get("paper_url") or source_url)
            if not matches and identity:
                matches = connection.execute("SELECT p.* FROM papers p JOIN paper_external_ids e ON e.paper_id=p.paper_id WHERE e.source='canonical_url' AND e.external_id=?", (identity,)).fetchall()
            if not matches and identity and identity.startswith("aaai:"):
                article_id = identity.removeprefix("aaai:")
                matches = connection.execute("SELECT * FROM papers WHERE LOWER(doi) GLOB ?", ("10.1609/aaai.*." + article_id,)).fetchall()
            for item in matches:
                same_context = item["venue"] == venue.acronym and item["year"] == record_year
                different_publication = kind == "journal_presentation" and item["dblp_record_key"] and str(item["dblp_record_key"]).startswith("journals/")
                if reason != "unclassified" and same_context and not different_publication:
                    remove_paper(connection, str(item["paper_id"]), reason)
            return {"status": "rejected"}
    candidates = (
        external_match
        if external_match
        else _identity_candidates(
            connection,
            venue=venue.acronym,
            year=record_year,
            title=title,
            doi=doi,
            provisional_only=False,
            url=record.get("paper_url") or source_url,
        )
    )
    if len(candidates) > 1:
        _record_merge_review(
            connection,
            source=source,
            external_id=source_id,
            venue=venue.acronym,
            year=record_year,
            title=title,
            candidate_keys=[
                str(candidate["dblp_key"])
                for candidate in candidates
            ],
            reason="multiple canonical identity candidates",
        )
        return {"status": "review"}
    if not candidates:
        suspected = _possible_title_variants(connection, venue=venue.acronym, year=record_year, title=title, authors=record.get("authors"))
        if suspected:
            _record_merge_review(connection, source=source, external_id=source_id, venue=venue.acronym, year=record_year, title=title, candidate_keys=suspected, reason="possible title revision; requires identity review")
            return {"status":"review"}

    abstract = normalize_abstract_text(record.get("abstract"))
    authors = _clean_authors(record.get("authors"))
    if candidates:
        candidate = candidates[0]
        storage_key = str(candidate["dblp_key"])
        published = (
            str(candidate["publication_status"]) == "published"
            or bool(candidate["dblp_record_key"])
        )
        connection.execute(
            """
            UPDATE papers
            SET title = CASE
                    WHEN publication_status = 'provisional' THEN ?
                    ELSE title
                END,
                abstract = COALESCE(abstract, ?),
                abstract_source = CASE
                    WHEN abstract IS NULL AND ? IS NOT NULL THEN ?
                    ELSE abstract_source
                END,
                abstract_status = CASE
                    WHEN abstract IS NOT NULL OR ? IS NOT NULL THEN 'found'
                    ELSE abstract_status
                END,
                abstract_source_url = CASE
                    WHEN abstract IS NULL AND ? IS NOT NULL THEN ?
                    ELSE abstract_source_url
                END,
                source_paper_id = COALESCE(source_paper_id, ?),
                document_url = COALESCE(document_url, ?),
                doi = COALESCE(doi, ?),
                doi_source = CASE
                    WHEN doi IS NULL AND ? IS NOT NULL THEN ?
                    ELSE doi_source
                END,
                metadata_source = CASE
                    WHEN publication_status = 'provisional' THEN ?
                    ELSE metadata_source
                END,
                last_seen_at = ?,
                updated_at = ?
            WHERE dblp_key = ?
            """,
            (
                title,
                abstract,
                abstract,
                source,
                abstract,
                abstract,
                source_url,
                source_id,
                source_url,
                doi,
                doi,
                source,
                source,
                now,
                now,
                storage_key,
            ),
        )
        paper_id = str(candidate["paper_id"])
        status = "matched_published" if published else "updated"
    else:
        paper_id = stable_paper_id(source, source_id)
        storage_key = f"local/{paper_id}"
        connection.execute(
            """
            INSERT INTO papers (
                dblp_key, paper_id, dblp_record_key,
                title, venue, venue_name, area, tier, year,
                publication_year, event_year, doi, doi_source,
                dblp_url, toc_url, document_url, pdf_url, track,
                publication_type, is_in_scope, scope_reason,
                abstract, abstract_source, abstract_status,
                abstract_source_url, source_paper_id,
                metadata_source, publication_status,
                first_seen_at, last_seen_at, updated_at
            ) VALUES (
                ?, ?, NULL,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                '', NULL, ?, ?, ?,
                ?, 1, 'main_proceedings',
                ?, ?, ?, ?, ?,
                ?, 'provisional',
                ?, ?, ?
            )
            """,
            (
                storage_key,
                paper_id,
                title,
                venue.acronym,
                venue.name,
                venue.area,
                venue.tier,
                record_year,
                record_year,
                record_year,
                doi,
                source if doi else None,
                source_url,
                record.get("pdf_url"),
                record.get("track"),
                venue.publication_type,
                abstract,
                source if abstract else None,
                "found" if abstract else "pending",
                source_url if abstract else None,
                source_id,
                source,
                now,
                now,
                now,
            ),
        )
        status = "inserted"

    _upsert_external_identity(
        connection,
        paper_id=paper_id,
        source=source,
        external_id=source_id,
        source_url=source_url,
        now=now,
    )
    values = {"record_type": kind}
    for field in ("venue", "venue_name", "publication_venue"):
        if record.get(field):
            values[field] = record[field]
    if kind == "position":
        values.update(is_in_scope=1, scope_reason=kind)
    if kind == "journal_presentation":
        values["bibliographic_year"] = None
    # A journal presentation is an event, not a replacement for a known
    # research publication. Its event type is recorded independently below.
    preserve_publication = candidates and (kind == "unclassified" or (published and kind == "journal_presentation" and candidate["record_type"] == "research"))
    if not preserve_publication:
        set_classification(connection, paper_id, values, source_url=record.get("classification_url") or source_url, priority=5 if kind == "unclassified" else 80 if record.get("record_type") else 10, evidence={"track":record.get("track")})
    register_presentation(connection, paper_id=paper_id, venue=record.get("venue") or venue.acronym, event_year=record_year, record_type=kind, source=source, external_id=source_id, source_url=source_url, title=title)
    register_strong_url(connection, paper_id, record.get("paper_url") or source_url)
    if authors:
        _save_official_authors(
            connection,
            dblp_key=storage_key,
            source=source,
            source_id=source_id,
            authors=authors,
            replace=(status != "matched_published"),
        )
    return {"status": status, "dblp_key": storage_key}


def _identity_candidates(
    connection: sqlite3.Connection,
    *,
    venue: str,
    year: int,
    title: str,
    doi: Any,
    provisional_only: bool,
    url: str | None = None,
) -> list[sqlite3.Row]:
    normalized_doi = normalize_doi(doi)
    if normalized_doi:
        doi_rows = connection.execute(
            """
            SELECT *
            FROM papers
            WHERE LOWER(doi) = ?
            """,
            (normalized_doi,),
        ).fetchall()
        if doi_rows:
            return doi_rows
    identity = strong_url_identity(url)
    if identity:
        matches = connection.execute("SELECT p.* FROM papers p JOIN paper_external_ids e ON e.paper_id=p.paper_id WHERE e.source='canonical_url' AND e.external_id=?", (identity,)).fetchall()
        if matches:
            return matches

    rows = connection.execute(
        """
        SELECT *
        FROM papers
        WHERE venue = ? AND year = ?
          AND (? = 0 OR publication_status = 'provisional')
        """,
        (venue, year, int(provisional_only)),
    ).fetchall()
    normalized = title_identity(title)
    return [
        row
        for row in rows
        if title_identity(str(row["title"])) == normalized
    ]


def _possible_title_variants(connection: sqlite3.Connection, *, venue: str, year: int, title: str, authors: Any = None) -> list[str]:
    """Hold uncertain revisions for review. Similarity never authorizes a merge."""
    normalized = title_identity(title)
    names = {person_identity(a["name"]) for a in _clean_authors(authors)}
    candidates = []
    author_column = "authors_json" if names else "NULL AS authors_json"
    for row in connection.execute(f"SELECT dblp_key,title,{author_column} FROM papers WHERE venue=? AND year=?",(venue,year)):
        other = title_identity(row["title"])
        # A cheap length/character bound avoids quadratic comparisons for most titles.
        ratio = SequenceMatcher(None, normalized, other)
        if ratio.quick_ratio() < (0.5 if names else 0.94):continue
        score = ratio.ratio()
        if len(normalized)>=32 and score>=0.94:
            candidates.append(str(row["dblp_key"]))
        elif names and score>=0.5:
            stored = {person_identity(a["name"]) for a in json.loads(row["authors_json"] or "[]")}
            overlap = names & stored
            if len(overlap)>=2 and len(overlap)>=0.6*min(len(names),len(stored)):
                candidates.append(str(row["dblp_key"]))
    return candidates


def _rekey_paper(
    connection: sqlite3.Connection,
    old_key: str,
    new_key: str,
) -> None:
    if old_key == new_key:
        return
    paper_id = connection.execute("SELECT paper_id FROM papers WHERE dblp_key=?", (old_key,)).fetchone()[0]
    add_alias(connection, old_key, paper_id, "DBLP reconciliation")
    connection.execute("PRAGMA defer_foreign_keys=ON")
    collision = connection.execute(
        "SELECT 1 FROM papers WHERE dblp_key = ?",
        (new_key,),
    ).fetchone()
    if collision is not None:
        raise PublicationSourceError(
            f"cannot reconcile paper onto existing key: {new_key}"
        )
    child_tables = (
        "abstract_attempts",
        "manual_abstract_reviews",
        "paper_authors",
        "paper_author_affiliations",
        "affiliation_attempts",
    )
    for table in child_tables:
        exists = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            (table,),
        ).fetchone()
        if exists:
            connection.execute(
                f"UPDATE {table} SET dblp_key = ? WHERE dblp_key = ?",
                (new_key, old_key),
            )
    connection.execute(
        "UPDATE papers SET dblp_key = ? WHERE dblp_key = ?",
        (new_key, old_key),
    )


def _upsert_external_identity(
    connection: sqlite3.Connection,
    *,
    paper_id: str,
    source: str,
    external_id: str,
    source_url: str | None,
    now: str,
) -> None:
    connection.execute(
        """
        INSERT INTO paper_external_ids (
            paper_id, source, external_id, source_url,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, external_id) DO UPDATE SET
            paper_id = excluded.paper_id,
            source_url = COALESCE(excluded.source_url, source_url),
            last_seen_at = excluded.last_seen_at
        """,
        (paper_id, source, external_id, source_url, now, now),
    )


def _save_official_authors(
    connection: sqlite3.Connection,
    *,
    dblp_key: str,
    source: str,
    source_id: str,
    authors: list[dict[str, Any]],
    replace: bool,
) -> None:
    existing_count = connection.execute(
        "SELECT COUNT(*) FROM paper_authors WHERE dblp_key = ?",
        (dblp_key,),
    ).fetchone()[0]
    existing_names = [person_identity(row[0]) for row in connection.execute("SELECT name FROM paper_authors WHERE dblp_key=? ORDER BY position", (dblp_key,))] if existing_count else []
    incoming_names = [person_identity(str(author["name"])) for author in authors]
    if existing_count and (not replace or existing_names == incoming_names):
        # Re-observing the same author list must not erase enriched affiliations
        # merely because a schedule page has no affiliation fields.
        _save_affiliations_for_existing_authors(
            connection,
            dblp_key=dblp_key,
            source=source,
            source_id=source_id,
            authors=authors,
        )
        return
    before_affiliations = affiliation_signature(connection, dblp_key)
    connection.execute(
        "DELETE FROM paper_author_affiliations WHERE dblp_key = ?",
        (dblp_key,),
    )
    connection.execute(
        "DELETE FROM paper_authors WHERE dblp_key = ?",
        (dblp_key,),
    )
    now = _now()
    serialized_authors = []
    affiliation_count = 0
    for position, author in enumerate(authors, start=1):
        name = str(author["name"])
        local_pid = (
            f"local:{source}:"
            f"{hashlib.sha256(name.casefold().encode()).hexdigest()[:20]}"
        )
        connection.execute(
            """
            INSERT INTO authors (dblp_pid, name, orcid)
            VALUES (?, ?, NULL)
            ON CONFLICT(dblp_pid) DO UPDATE SET name = excluded.name
            """,
            (local_pid, name),
        )
        connection.execute(
            """
            INSERT INTO paper_authors (
                dblp_key, position, dblp_pid, name, orcid
            ) VALUES (?, ?, ?, ?, NULL)
            """,
            (dblp_key, position, local_pid, name),
        )
        serialized_authors.append(
            {
                "position": position,
                "name": name,
                "dblp_pid": local_pid,
                "orcid": None,
            }
        )
        for affiliation_position, display_name in enumerate(
            author.get("affiliations", ()),
            start=1,
        ):
            institution_id = (
                f"local:{source}:"
                f"{hashlib.sha256(display_name.casefold().encode()).hexdigest()[:20]}"
            )
            connection.execute(
                """
                INSERT INTO institutions (
                    institution_id, display_name, ror, country_code,
                    institution_type, source, updated_at
                ) VALUES (?, ?, NULL, NULL, NULL, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    updated_at = excluded.updated_at
                """,
                (institution_id, display_name, source, now),
            )
            connection.execute(
                """
                INSERT INTO paper_author_affiliations (
                    dblp_key, author_position, affiliation_position,
                    institution_id, display_name, raw_affiliation,
                    source, source_work_id, match_method,
                    match_confidence, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?,
                          'official_author_mapping', 1.0, ?)
                """,
                (
                    dblp_key,
                    position,
                    affiliation_position,
                    institution_id,
                    display_name,
                    display_name,
                    source,
                    source_id,
                    now,
                ),
            )
            affiliation_count += 1
    connection.execute(
        """
        UPDATE papers
        SET authors_json = ?, author_names = ?,
            affiliation_status = ?,
            affiliation_source = ?,
            affiliation_fetched_at = ?
        WHERE dblp_key = ?
        """,
        (
            json.dumps(
                serialized_authors,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            ", ".join(author["name"] for author in serialized_authors),
            "found" if affiliation_count else "not_found",
            source if affiliation_count else None,
            now,
            dblp_key,
        ),
    )
    mark_affiliation_change(
        connection,
        dblp_key,
        before_affiliations,
        now=now,
    )


def _save_affiliations_for_existing_authors(
    connection: sqlite3.Connection,
    *,
    dblp_key: str,
    source: str,
    source_id: str,
    authors: list[dict[str, Any]],
) -> None:
    stored_authors = connection.execute(
        """
        SELECT position, name
        FROM paper_authors
        WHERE dblp_key = ?
        ORDER BY position
        """,
        (dblp_key,),
    ).fetchall()
    by_name: dict[str, list[int]] = {}
    for position, name in stored_authors:
        by_name.setdefault(
            _author_identity_name(str(name)),
            [],
        ).append(int(position))

    mappings: list[tuple[int, list[str]]] = []
    for source_position, author in enumerate(authors, start=1):
        affiliations = list(author.get("affiliations", ()))
        if not affiliations:
            continue
        normalized_name = _author_identity_name(str(author["name"]))
        stored_at_position = next(
            (
                str(name)
                for position, name in stored_authors
                if int(position) == source_position
            ),
            None,
        )
        if (
            stored_at_position is not None
            and _author_identity_name(stored_at_position)
            == normalized_name
        ):
            mappings.append((source_position, affiliations))
            continue
        name_matches = by_name.get(normalized_name, [])
        if len(name_matches) == 1:
            mappings.append((name_matches[0], affiliations))
    if not mappings:
        return

    before_affiliations = affiliation_signature(connection, dblp_key)
    connection.execute(
        "DELETE FROM paper_author_affiliations WHERE dblp_key = ?",
        (dblp_key,),
    )
    now = _now()
    stored = 0
    for author_position, affiliations in mappings:
        for affiliation_position, display_name in enumerate(
            affiliations,
            start=1,
        ):
            institution_id = (
                f"local:{source}:"
                f"{hashlib.sha256(display_name.casefold().encode()).hexdigest()[:20]}"
            )
            connection.execute(
                """
                INSERT INTO institutions (
                    institution_id, display_name, ror, country_code,
                    institution_type, source, updated_at
                ) VALUES (?, ?, NULL, NULL, NULL, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    updated_at = excluded.updated_at
                """,
                (institution_id, display_name, source, now),
            )
            connection.execute(
                """
                INSERT INTO paper_author_affiliations (
                    dblp_key, author_position, affiliation_position,
                    institution_id, display_name, raw_affiliation,
                    source, source_work_id, match_method,
                    match_confidence, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?,
                          'official_author_name', 1.0, ?)
                """,
                (
                    dblp_key,
                    author_position,
                    affiliation_position,
                    institution_id,
                    display_name,
                    display_name,
                    source,
                    source_id,
                    now,
                ),
            )
            stored += 1
    connection.execute(
        """
        UPDATE papers
        SET affiliation_status = ?,
            affiliation_source = ?,
            affiliation_fetched_at = ?
        WHERE dblp_key = ?
        """,
        (
            "found" if stored else "not_found",
            source if stored else None,
            now,
            dblp_key,
        ),
    )
    mark_affiliation_change(
        connection,
        dblp_key,
        before_affiliations,
        now=now,
    )


def _author_identity_name(value: str) -> str:
    value = re.sub(r"\s+\d{4}$", "", value.strip())
    return " ".join(
        re.sub(r"[^\w]+", " ", value.casefold()).split()
    )


def _clean_authors(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    authors: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())
        if not name:
            continue
        raw_affiliations = item.get("affiliations")
        affiliations = (
            [
                " ".join(str(affiliation).split())
                for affiliation in raw_affiliations
                if str(affiliation).strip()
            ]
            if isinstance(raw_affiliations, list)
            else []
        )
        authors.append(
            {
                "name": name,
                "affiliations": list(dict.fromkeys(affiliations)),
            }
        )
    return authors


def _record_merge_review(
    connection: sqlite3.Connection,
    *,
    source: str,
    external_id: str,
    venue: str,
    year: int,
    title: str,
    candidate_keys: Iterable[str],
    reason: str,
) -> None:
    connection.execute(
        """
        INSERT INTO metadata_merge_reviews (
            source, external_id, venue, year, title,
            candidate_keys_json, reason, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        ON CONFLICT(source, external_id, status) DO UPDATE SET
            candidate_keys_json = excluded.candidate_keys_json,
            reason = excluded.reason,
            created_at = excluded.created_at
        """,
        (
            source,
            external_id,
            venue,
            year,
            title,
            json.dumps(
                list(candidate_keys),
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            reason,
            _now(),
        ),
    )


def _request_text(url: str, *, attempts: int = 3) -> str:
    last_error: Exception | None = None
    for attempt in range(attempts):
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": (
                    "text/html, application/xhtml+xml, application/json, "
                    "text/plain, application/x-bibtex, */*"
                ),
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                body = response.read()
                encoding = str(
                    response.headers.get("Content-Encoding") or ""
                ).casefold()
                if encoding == "gzip" or body.startswith(b"\x1f\x8b"):
                    body = gzip.decompress(body)
                charset = (
                    response.headers.get_content_charset() or "utf-8"
                )
                text = body.decode(charset, errors="replace")
                if _is_anti_bot_challenge(text):
                    raise PublicationSourceBlockedError(
                        "source returned an anti-bot challenge"
                    )
                return text
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 403:
                raise PublicationSourceBlockedError(
                    "source returned HTTP 403 (access blocked, likely anti-bot challenge)"
                ) from exc
            if exc.code not in RETRYABLE_HTTP_STATUS:
                break
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
        if attempt + 1 < attempts:
            time.sleep(2 ** attempt)
    if isinstance(last_error, urllib.error.HTTPError):
        raise PublicationSourceError(
            f"request failed with HTTP {last_error.code}: {url}"
        ) from last_error
    if isinstance(last_error, (urllib.error.URLError, TimeoutError)):
        raise PublicationSourceTransportError(
            f"request failed: {url}: {last_error}"
        ) from last_error
    raise PublicationSourceError(
        f"request failed: {url}: {last_error}"
    ) from last_error


def _is_anti_bot_challenge(text: str) -> bool:
    normalized = " ".join(text.split()).casefold()
    return (
        "one moment, please" in normalized
        and "window.location.reload" in normalized
    ) or "please wait while your request is being verified" in normalized


def _source_error(url: str, error: PublicationSourceError) -> dict[str, str]:
    result = {"url": url, "error": str(error)}
    if isinstance(error, PublicationSourceBlockedError):
        result["kind"] = "blocked"
    return result


def _request_text_via_reader(url: str) -> str | None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    reader_url = "https://r.jina.ai/http://" + parsed.netloc + parsed.path
    if parsed.query:
        reader_url += "?" + parsed.query
    request = urllib.request.Request(
        reader_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html, */*",
            "X-Return-Format": "html",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def _source_year_error(
    source: PrepublicationSource,
    text: str,
    *,
    expected_year: int,
) -> str | None:
    if source.source_id != "micro_program":
        return None
    title = re.search(
        r"<title[^>]*>\s*MICRO\s+(?P<year>20\d{2})",
        text,
        flags=re.IGNORECASE,
    )
    if title is None:
        return None
    declared_year = int(title.group("year"))
    if declared_year == expected_year:
        return None
    return (
        f"MICRO page declares year {declared_year}, "
        f"expected {expected_year}"
    )


class _VoidSafeHtmlParser(HTMLParser):
    def handle_startendtag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        self.handle_starttag(tag, attrs)


class _CcsAcceptedPapersHtmlParser(_VoidSafeHtmlParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.records: list[dict[str, Any]] = []
        self._table_depth = 0
        self._row_depth = 0
        self._cell_depth = 0
        self._cell_buffer: list[str] = []
        self._cells: list[str] = []
        self._track = "First Cycle"
        self._heading_depth = 0
        self._heading_buffer: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        attributes = dict(attrs)
        if self._heading_depth:
            if tag not in _VOID_ELEMENTS:
                self._heading_depth += 1
            return
        if tag == "h3" and not self._table_depth:
            self._heading_depth = 1
            self._heading_buffer = []
            return
        if self._cell_depth:
            if tag == "br":
                self._cell_buffer.append("\n")
            elif tag not in _VOID_ELEMENTS:
                self._cell_depth += 1
            return
        if self._row_depth:
            if tag in {"td", "th"}:
                self._cell_depth = 1
                self._cell_buffer = []
            elif tag not in _VOID_ELEMENTS:
                self._row_depth += 1
            return
        classes = set(str(attributes.get("class") or "").split())
        if tag == "table" and "accepted-papers-table" in classes:
            self._table_depth = 1
        elif self._table_depth and tag == "tr":
            self._row_depth = 1
            self._cells = []
        elif self._table_depth and tag not in _VOID_ELEMENTS:
            self._table_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self._heading_depth:
            self._heading_depth -= 1
            if self._heading_depth == 0:
                heading = " ".join(" ".join(self._heading_buffer).split())
                if heading:
                    self._track = heading
                self._heading_buffer = []
            return
        if self._cell_depth:
            if tag in {"td", "th"}:
                self._cell_depth = 0
                self._cells.append("".join(self._cell_buffer))
                self._cell_buffer = []
            else:
                self._cell_depth -= 1
            return
        if not self._row_depth:
            return
        if tag == "tr":
            self._row_depth = 0
            if len(self._cells) >= 2 and self._cells[0].strip().casefold() != "title":
                self._finish_row(self._cells[0], self._cells[1])
            self._cells = []
        elif self._table_depth > 1:
            self._table_depth -= 1
        elif tag == "table":
            self._table_depth = 0

    def handle_data(self, data: str) -> None:
        if self._heading_depth:
            self._heading_buffer.append(data)
        elif self._cell_depth:
            self._cell_buffer.append(data)

    def _finish_row(self, raw_title: str, raw_authors: str) -> None:
        title = " ".join(raw_title.split())
        if not title:
            return
        authors = []
        for line in raw_authors.splitlines():
            value = " ".join(line.split())
            if not value:
                continue
            name, affiliation = _terminal_parenthetical(value)
            authors.append(
                {
                    "name": name,
                    "affiliations": [affiliation] if affiliation else [],
                }
            )
        source_id = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
        self.records.append(
            {
                "source_id": source_id or _title_source_id(self.year, title),
                "title": title,
                "authors": authors,
                "year": self.year,
                "url": f"{self.base_url}#{source_id}",
                "track": self._track,
            }
        )


class _IcmlScheduleParser(_VoidSafeHtmlParser):
    def __init__(self, *, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.year = year
        self.cards: list[dict[str, str]] = []
        self._card_depth = 0
        self._card: dict[str, str] | None = None
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        if self._card is None:
            if tag == "div" and "maincard" in classes:
                match = re.search(
                    r"^maincard_(?P<id>\d+)$",
                    str(attributes.get("id") or ""),
                )
                if match:
                    self._card = {
                        "source_id": match.group("id"),
                        "title": "",
                        "authors": "",
                        "track": "Poster",
                    }
                    self._card_depth = 1
            return
        if self._capture is not None:
            if tag not in _VOID_ELEMENTS:
                self._capture_depth += 1
            return
        if tag == "div" and "maincardBody" in classes:
            self._capture = "title"
            self._capture_depth = 1
            self._buffer = []
        elif tag == "div" and "maincardFooter" in classes:
            self._capture = "authors"
            self._capture_depth = 1
            self._buffer = []
        elif tag not in _VOID_ELEMENTS:
            self._card_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self._card is None:
            return
        if self._capture is not None:
            if tag in _VOID_ELEMENTS:
                return
            self._capture_depth -= 1
            if self._capture_depth == 0:
                value = " ".join(" ".join(self._buffer).split())
                self._card[self._capture] = value
                self._capture = None
                self._buffer = []
            return
        if tag not in _VOID_ELEMENTS:
            self._card_depth -= 1
            if self._card_depth == 0:
                if self._card["title"]:
                    self.cards.append(self._card)
                self._card = None

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)


def _split_icml_authors(value: str) -> list[str]:
    return [
        name
        for name in (
            " ".join(part.split())
            for part in re.split(
                r"\s*(?:\?|\u00b7|\u2022|\u22c5)\s*",
                value,
            )
        )
        if name
    ]


class _ProceedingsIndexParser(_VoidSafeHtmlParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.records: list[dict[str, Any]] = []
        self._href: str | None = None
        self._depth = 0
        self._buffer: list[str] = []
        self._authors_depth = 0
        self._authors_buffer: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        if self._authors_depth:
            if tag not in _VOID_ELEMENTS:
                self._authors_depth += 1
            return
        if self._href is not None:
            if tag not in _VOID_ELEMENTS:
                self._depth += 1
            return
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        if tag == "span" and "paper-authors" in classes and self.records:
            self._authors_depth = 1
            self._authors_buffer = []
            return
        if tag != "a":
            return
        href = str(attributes.get("href") or "")
        link_title = str(attributes.get("title") or "").casefold()
        if (
            "abstract" not in href.casefold()
            or (
                link_title
                and link_title not in {"paper title", "abstract"}
            )
        ):
            return
        self._href = href
        self._depth = 1
        self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if self._authors_depth:
            self._authors_depth -= 1
            if self._authors_depth == 0:
                value = " ".join(
                    " ".join(self._authors_buffer).split()
                )
                self.records[-1]["authors"] = [
                    {"name": name, "affiliations": []}
                    for name in _split_author_names(value)
                ]
                self._authors_buffer = []
            return
        if self._href is None:
            return
        self._depth -= 1
        if self._depth:
            return
        title = " ".join(" ".join(self._buffer).split())
        url = urllib.parse.urljoin(self.base_url, self._href)
        if title:
            source_id = urllib.parse.urlsplit(url).path.strip("/") or url
            track_match = re.search(
                r"-Abstract-(?P<track>[^/.]+)\.html$",
                urllib.parse.urlsplit(url).path,
                flags=re.IGNORECASE,
            )
            track = (
                track_match.group("track").replace("_", " ")
                if track_match
                else None
            )
            self.records.append(
                {
                    "source_id": source_id,
                    "title": title,
                    "authors": [],
                    "year": self.year,
                    "url": url,
                    "track": track,
                }
            )
        self._href = None
        self._depth = 0
        self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._authors_depth:
            self._authors_buffer.append(data)
        elif self._href is not None:
            self._buffer.append(data)


class _AaaiIssueLinkParser(_VoidSafeHtmlParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.issue_urls: dict[str, str] = {}
        self._href: str | None = None
        self._depth = 0
        self._buffer: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if self._href is not None:
            if tag.casefold() not in _VOID_ELEMENTS:
                self._depth += 1
            return
        if tag.casefold() != "a":
            return
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        href = str(attributes.get("href") or "")
        if "title" not in classes or "/issue/view/" not in href:
            return
        self._href = href
        self._depth = 1
        self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if self._href is None:
            return
        self._depth -= 1
        if self._depth:
            return
        value = " ".join(" ".join(self._buffer).split())
        expected = re.compile(
            rf".*\b(?:AAAI|IAAI|EAAI)-{self.year % 100:02d}\b.*",
            flags=re.IGNORECASE,
        )
        if expected.fullmatch(value):
            url = urllib.parse.urljoin(self.base_url, self._href)
            self.issue_urls[url] = value
        self._href = None
        self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._buffer.append(data)


class _OjsIssueParser(_VoidSafeHtmlParser):
    def __init__(
        self,
        *,
        base_url: str,
        year: int,
        track: str | None,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.track = track
        self.records: list[dict[str, Any]] = []
        self._record: dict[str, Any] | None = None
        self._record_depth = 0
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []
        self._href: str | None = None
        self._section_buffer: list[str] | None = None
        self._section: str | None = None

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        if self._record is None:
            if tag == "h2":
                self._section_buffer = []
            if tag == "div" and "obj_article_summary" in classes:
                self._record = {}
                self._record_depth = 1
            return
        if tag not in _VOID_ELEMENTS:
            self._record_depth += 1
        if self._capture is not None:
            if tag not in _VOID_ELEMENTS:
                self._capture_depth += 1
            return
        if tag == "a" and str(attributes.get("id") or "").startswith(
            "article-"
        ):
            self._capture = "title"
            self._capture_depth = 1
            self._buffer = []
            self._href = str(attributes.get("href") or "")
        elif tag == "div" and "authors" in classes:
            self._capture = "authors"
            self._capture_depth = 1
            self._buffer = []
        elif tag == "a" and "pdf" in classes:
            self._record["pdf_url"] = urllib.parse.urljoin(
                self.base_url,
                str(attributes.get("href") or ""),
            )

    def handle_endtag(self, tag: str) -> None:
        if self._record is None:
            if tag.casefold() == "h2" and self._section_buffer is not None:
                self._section = " ".join(" ".join(self._section_buffer).split())
                self._section_buffer = None
            return
        if self._capture is not None:
            self._capture_depth -= 1
            if self._capture_depth == 0:
                value = " ".join(" ".join(self._buffer).split())
                if self._capture == "title":
                    self._record["title"] = value
                    self._record["url"] = urllib.parse.urljoin(
                        self.base_url,
                        self._href or "",
                    )
                else:
                    self._record["authors"] = [
                        {"name": name, "affiliations": []}
                        for name in _split_author_names(value)
                    ]
                self._capture = None
                self._buffer = []
                self._href = None
        self._record_depth -= 1
        if self._record_depth == 0:
            self._finish_record()

    def handle_data(self, data: str) -> None:
        if self._section_buffer is not None:
            self._section_buffer.append(data)
        if self._capture is not None:
            self._buffer.append(data)

    def _finish_record(self) -> None:
        if self._record is None:
            return
        title = str(self._record.get("title") or "").strip()
        url = str(self._record.get("url") or "").strip()
        if title and url:
            path = urllib.parse.urlsplit(url).path.strip("/")
            self.records.append(
                {
                    "source_id": path or url,
                    "title": title,
                    "authors": self._record.get("authors", []),
                    "year": self.year,
                    "url": url,
                    "pdf_url": self._record.get("pdf_url"),
                    "track": self._section or self.track,
                    "record_type": infer_type(title, self._section or self.track),
                    "venue": "IAAI" if (self._section or "").startswith("IAAI") else "EAAI" if (self._section or "").startswith("EAAI") else "AAAI",
                    "venue_name": "Innovative Applications of Artificial Intelligence" if (self._section or "").startswith("IAAI") else "Educational Advances in Artificial Intelligence" if (self._section or "").startswith("EAAI") else "AAAI Conference on Artificial Intelligence",
                }
            )
        self._record = None
        self._record_depth = 0


class _IeeeSpAcceptedParser(_VoidSafeHtmlParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.records: list[dict[str, Any]] = []
        self._record: dict[str, Any] | None = None
        self._record_depth = 0
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []
        self._author_events: list[tuple[str, str]] = []
        self._href: str | None = None

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        if self._record is None:
            if tag == "div" and "list-group-item" in classes:
                self._record = {}
                self._record_depth = 1
            return
        if tag not in _VOID_ELEMENTS:
            self._record_depth += 1
        if self._capture is not None:
            if tag not in _VOID_ELEMENTS:
                self._capture_depth += 1
            if self._capture == "authors":
                if tag == "sup":
                    self._author_events.append(("marker_start", ""))
                elif tag == "br":
                    self._author_events.append(("line_break", ""))
            return
        if tag == "a" and str(attributes.get("href") or "").startswith(
            "#collapse-"
        ):
            self._capture = "title"
            self._capture_depth = 1
            self._buffer = []
            self._href = str(attributes.get("href") or "")
        elif tag == "div" and "authorlist" in classes:
            self._capture = "authors"
            self._capture_depth = 1
            self._author_events = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self._record is None:
            return
        if self._capture is not None:
            if self._capture == "authors" and tag == "sup":
                self._author_events.append(("marker_end", ""))
            self._capture_depth -= 1
            if self._capture_depth == 0:
                if self._capture == "title":
                    self._record["title"] = " ".join(
                        " ".join(self._buffer).split()
                    )
                    self._record["source_id"] = (
                        f"sp{self.year}:"
                        f"{(self._href or '').lstrip('#')}"
                    )
                else:
                    self._record["authors"] = (
                        _parse_numbered_author_events(self._author_events)
                    )
                self._capture = None
                self._buffer = []
        self._record_depth -= 1
        if self._record_depth == 0:
            title = str(self._record.get("title") or "").strip()
            source_id = str(
                self._record.get("source_id") or ""
            ).strip()
            if title and source_id:
                self.records.append(
                    {
                        "source_id": source_id,
                        "title": title,
                        "authors": self._record.get("authors", []),
                        "year": self.year,
                        "url": self.base_url,
                    }
                )
            self._record = None

    def handle_data(self, data: str) -> None:
        if self._capture == "authors":
            self._author_events.append(("text", data))
        elif self._capture is not None:
            self._buffer.append(data)


class _NdssAcceptedParser(_VoidSafeHtmlParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.records: list[dict[str, Any]] = []
        self._record: dict[str, Any] | None = None
        self._record_depth = 0
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []
        self._href: str | None = None

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        if self._record is None:
            if tag == "div" and "pt-cv-content-item" in classes:
                self._record = {}
                self._record_depth = 1
            return
        if tag not in _VOID_ELEMENTS:
            self._record_depth += 1
        if self._capture is not None:
            if tag not in _VOID_ELEMENTS:
                self._capture_depth += 1
            return
        if tag == "a" and "/ndss-paper/" in str(
            attributes.get("href") or ""
        ):
            self._capture = "title"
            self._capture_depth = 1
            self._buffer = []
            self._href = str(attributes.get("href") or "")
        elif (
            tag == "div"
            and "pt-cv-ctf-display_authors" in classes
        ):
            self._capture = "authors"
            self._capture_depth = 1
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if self._record is None:
            return
        if self._capture is not None:
            self._capture_depth -= 1
            if self._capture_depth == 0:
                value = " ".join(" ".join(self._buffer).split())
                if self._capture == "title":
                    self._record["title"] = value
                    self._record["url"] = urllib.parse.urljoin(
                        self.base_url,
                        self._href or "",
                    )
                else:
                    self._record["authors"] = (
                        _parse_parenthesized_authors(value)
                    )
                self._capture = None
                self._buffer = []
        self._record_depth -= 1
        if self._record_depth == 0:
            self._finish_record()

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)

    def _finish_record(self) -> None:
        if self._record is None:
            return
        title = str(self._record.get("title") or "").strip()
        url = str(self._record.get("url") or "").strip()
        if title and url:
            path = urllib.parse.urlsplit(url).path.strip("/") or url
            source_id = f"{self.year}:{path}"
            self.records.append(
                {
                    "source_id": source_id,
                    "title": title,
                    "authors": self._record.get("authors", []),
                    "year": self.year,
                    "url": url,
                }
            )
        self._record = None


class _ArchitectureProgramParser(_VoidSafeHtmlParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.records: list[dict[str, Any]] = []
        self._record: dict[str, Any] | None = None
        self._record_depth = 0
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        classes = set(str(dict(attrs).get("class") or "").split())
        if self._record is None:
            if tag == "div" and "paper" in classes:
                self._record = {}
                self._record_depth = 1
            return
        if tag not in _VOID_ELEMENTS:
            self._record_depth += 1
        if self._capture is not None:
            if tag not in _VOID_ELEMENTS:
                self._capture_depth += 1
            return
        if "paper-title" in classes:
            self._capture = "title"
        elif "paper-authors" in classes:
            self._capture = "authors"
        if self._capture is not None:
            self._capture_depth = 1
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if self._record is None:
            return
        if self._capture is not None:
            self._capture_depth -= 1
            if self._capture_depth == 0:
                value = " ".join(" ".join(self._buffer).split())
                if self._capture == "title":
                    self._record["title"] = value
                else:
                    self._record["authors"] = (
                        _parse_parenthesized_authors(value)
                    )
                self._capture = None
                self._buffer = []
        self._record_depth -= 1
        if self._record_depth == 0:
            title = str(self._record.get("title") or "").strip()
            if title:
                self.records.append(
                    {
                        "source_id": _title_source_id(
                            self.year,
                            title,
                        ),
                        "title": title,
                        "authors": self._record.get("authors", []),
                        "year": self.year,
                        "url": self.base_url,
                    }
                )
            self._record = None

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)


class _ResearchrMainTrackParser(_VoidSafeHtmlParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.records: list[dict[str, Any]] = []
        self._record: dict[str, Any] | None = None
        self._row_depth = 0
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []
        self._performers_depth = 0

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        if self._record is None:
            if tag == "tr" and attributes.get("data-slot-id"):
                self._record = {
                    "slot_id": str(attributes["data-slot-id"]),
                    "authors": [],
                    "tracks": [],
                }
                self._row_depth = 1
            return
        if tag not in _VOID_ELEMENTS:
            self._row_depth += 1
        facet = str(attributes.get("data-facet-track") or "").strip()
        if facet:
            self._record["tracks"].append(facet)
        if self._performers_depth and tag not in _VOID_ELEMENTS:
            self._performers_depth += 1
        if self._capture is not None:
            if tag not in _VOID_ELEMENTS:
                self._capture_depth += 1
            return
        if tag == "div" and "performers" in classes:
            self._performers_depth = 1
            return
        if self._performers_depth:
            if tag == "a" and "navigate" in classes:
                self._capture = "author"
            elif tag == "span" and "prog-aff" in classes:
                self._capture = "affiliation"
        elif tag == "a" and attributes.get("data-event-modal"):
            self._record["modal_id"] = str(
                attributes["data-event-modal"]
            )
            self._capture = "title"
        elif tag == "div" and "event-type" in classes:
            self._capture = "event_type"
        elif tag == "div" and "prog-track" in classes:
            self._capture = "track"
        if self._capture is not None:
            self._capture_depth = 1
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if self._record is None:
            return
        if self._capture is not None:
            self._capture_depth -= 1
            if self._capture_depth == 0:
                value = " ".join(" ".join(self._buffer).split())
                if self._capture == "author" and value:
                    self._record["authors"].append(
                        {"name": value, "affiliations": []}
                    )
                elif (
                    self._capture == "affiliation"
                    and value
                    and self._record["authors"]
                ):
                    self._record["authors"][-1]["affiliations"] = [
                        value
                    ]
                elif self._capture == "track":
                    self._record["tracks"].append(value)
                else:
                    self._record[self._capture] = value
                self._capture = None
                self._buffer = []
        if self._performers_depth:
            self._performers_depth -= 1
        self._row_depth -= 1
        if self._row_depth == 0:
            self._finish_record()

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)

    def _finish_record(self) -> None:
        if self._record is None:
            return
        title = str(self._record.get("title") or "").strip()
        event_type = str(
            self._record.get("event_type") or ""
        ).casefold()
        tracks = {
            str(track).strip().casefold()
            for track in self._record.get("tracks", [])
        }
        is_main = bool(
            tracks
            & {
                "main conference",
                "hpca main conference",
            }
        )
        if title and is_main and (not event_type or event_type == "talk"):
            source_id = str(
                self._record.get("modal_id")
                or self._record.get("slot_id")
                or _title_source_id(self.year, title)
            )
            self.records.append(
                {
                    "source_id": source_id,
                    "title": title,
                    "authors": self._record.get("authors", []),
                    "year": self.year,
                    "url": self.base_url,
                    "track": "Main Conference",
                }
            )
        self._record = None
        self._row_depth = 0
        self._performers_depth = 0


class _UsenixAcceptedPapersParser(HTMLParser):
    def __init__(self, *, base_url: str, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.year = year
        self.records: list[dict[str, Any]] = []
        self._record: dict[str, Any] | None = None
        self._article_depth = 0
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []
        self._people_events: list[tuple[str, str]] = []
        self._title_href: str | None = None

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.casefold()
        attributes = dict(attrs)
        classes = set(str(attributes.get("class") or "").split())
        if self._record is None:
            if tag == "article" and "node-paper" in classes:
                self._record = {}
                self._article_depth = 1
            return

        if tag == "article":
            self._article_depth += 1
        if "field-name-field-presented-by" in classes:
            self._record["record_type"] = "invited_talk"
        if self._capture is not None:
            if tag not in _VOID_ELEMENTS:
                self._capture_depth += 1
            if self._capture == "people" and tag == "em":
                self._people_events.append(("affiliation_start", ""))
            return

        if tag == "a" and self._record.get("title") is None:
            href = str(attributes.get("href") or "")
            if "/presentation/" in href:
                self._capture = "title"
                self._capture_depth = 1
                self._buffer = []
                self._title_href = href
                return
        if "field-name-field-paper-people-text" in classes:
            self._capture = "people"
            self._capture_depth = 1
            self._people_events = []
            return
        if "field-name-field-paper-description-long" in classes:
            self._capture = "abstract"
            self._capture_depth = 1
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self._record is None:
            return
        if self._capture is not None:
            if self._capture == "people" and tag == "em":
                self._people_events.append(("affiliation_end", ""))
            self._capture_depth -= 1
            if self._capture_depth == 0:
                self._finish_capture()
            return
        if tag == "article":
            self._article_depth -= 1
            if self._article_depth == 0:
                self._finish_record()

    def handle_data(self, data: str) -> None:
        if self._capture == "people":
            self._people_events.append(("text", data))
        elif self._capture is not None:
            self._buffer.append(data)

    def _finish_capture(self) -> None:
        if self._record is None or self._capture is None:
            return
        if self._capture == "title":
            title = " ".join(" ".join(self._buffer).split())
            if title:
                self._record["title"] = title
                self._record["url"] = urllib.parse.urljoin(
                    self.base_url,
                    self._title_href or "",
                )
        elif self._capture == "abstract":
            abstract = normalize_abstract_text(
                " ".join(" ".join(self._buffer).split())
            )
            if abstract:
                self._record["abstract"] = abstract
        elif self._capture == "people":
            self._record["authors"] = _parse_usenix_people(
                self._people_events
            )
        self._capture = None
        self._capture_depth = 0
        self._buffer = []

    def _finish_record(self) -> None:
        if self._record is None:
            return
        title = str(self._record.get("title") or "").strip()
        url = str(self._record.get("url") or "").strip()
        if title and url:
            source_id = urllib.parse.urlsplit(url).path.strip("/")
            self.records.append(
                {
                    "source_id": source_id or url,
                    "title": title,
                    "abstract": self._record.get("abstract"),
                    "authors": self._record.get("authors", []),
                    "year": self.year,
                    "url": url,
                    "track": _usenix_cycle(self.base_url),
                    "record_type": "award_discussion" if url.rstrip("/").endswith("/tot-discussion") else self._record.get("record_type", "research"),
                }
            )
        self._record = None
        self._article_depth = 0
        self._title_href = None


def _parse_numbered_author_events(
    events: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    pieces: list[str] = []
    in_marker = False
    marker_buffer: list[str] = []
    for event, value in events:
        if event == "marker_start":
            in_marker = True
            marker_buffer = []
        elif event == "marker_end":
            marker = "".join(marker_buffer).strip()
            if marker:
                pieces.append(f"[[{marker}]]")
            in_marker = False
        elif event == "line_break":
            pieces.append("\n")
        elif in_marker:
            marker_buffer.append(value)
        else:
            pieces.append(value)
    lines = [
        line.strip()
        for line in html.unescape("".join(pieces)).splitlines()
        if line.strip()
    ]
    author_text = lines[0] if lines else ""
    affiliation_text = " ".join(lines[1:])
    affiliations: dict[str, str] = {}
    definitions = list(
        re.finditer(
            r"\[\[(?P<marker>\d+)\]\]\s*:?\s*",
            affiliation_text,
        )
    )
    for position, match in enumerate(definitions):
        end = (
            definitions[position + 1].start()
            if position + 1 < len(definitions)
            else len(affiliation_text)
        )
        value = re.sub(
            r"^[,;\s]+|[,;\s]+$",
            "",
            affiliation_text[match.end() : end],
        )
        value = " ".join(value.split())
        if value:
            affiliations[match.group("marker")] = value

    authors = []
    author_text = re.sub(r",\s*(?=\[\[)", "", author_text)
    protected_author_text = re.sub(
        r"\[\[[\d,\s]+\]\]",
        lambda match: match.group(0).replace(",", "\x00"),
        author_text,
    )
    for raw_author in re.split(r"\s*,\s*", protected_author_text):
        raw_author = raw_author.replace("\x00", ",")
        markers = [
            marker
            for marker_group in re.findall(
                r"\[\[([\d,\s]+)\]\]",
                raw_author,
            )
            for marker in re.findall(r"\d+", marker_group)
        ]
        name = re.sub(r"\[\[[\d,\s]+\]\]", "", raw_author)
        name = re.sub(r"^[,;\s]+|[,;\s]+$", "", name)
        name = " ".join(name.split())
        if name:
            authors.append(
                {
                    "name": name,
                    "affiliations": list(
                        dict.fromkeys(
                            affiliations[marker]
                            for marker in markers
                            if marker in affiliations
                        )
                    ),
                }
            )
    return authors


def _parse_parenthesized_authors(value: str) -> list[dict[str, Any]]:
    pieces = _split_top_level(value, delimiters={",", ";"})
    authors: list[dict[str, Any]] = []
    pending_names: list[str] = []
    for piece in pieces:
        piece = " ".join(piece.split()).strip(" ,;")
        if not piece:
            continue
        name, affiliation = _terminal_parenthetical(piece)
        if affiliation is None:
            pending_names.append(name)
            continue
        names = [*pending_names, name]
        pending_names = []
        for author_name in names:
            author_name = " ".join(author_name.split()).strip(" ,;")
            if author_name:
                authors.append(
                    {
                        "name": author_name,
                        "affiliations": [affiliation],
                    }
                )
    authors.extend(
        {
            "name": " ".join(name.split()).strip(" ,;"),
            "affiliations": [],
        }
        for name in pending_names
        if name.strip(" ,;")
    )
    return authors


def _split_top_level(
    value: str,
    *,
    delimiters: set[str],
) -> list[str]:
    pieces: list[str] = []
    buffer: list[str] = []
    depth = 0
    for character in html.unescape(value):
        if character == "(":
            depth += 1
        elif character == ")" and depth:
            depth -= 1
        if character in delimiters and depth == 0:
            pieces.append("".join(buffer))
            buffer = []
        else:
            buffer.append(character)
    pieces.append("".join(buffer))
    return pieces


def _terminal_parenthetical(
    value: str,
) -> tuple[str, str | None]:
    value = value.strip()
    if not value.endswith(")"):
        return value, None
    depth = 0
    opening: int | None = None
    for position in range(len(value) - 1, -1, -1):
        character = value[position]
        if character == ")":
            depth += 1
        elif character == "(":
            depth -= 1
            if depth == 0:
                opening = position
                break
    if opening is None:
        return value, None
    name = value[:opening].strip()
    affiliation = " ".join(value[opening + 1 : -1].split())
    if not name or not affiliation:
        return value, None
    return name, affiliation


def _title_source_id(year: int, title: str) -> str:
    digest = hashlib.sha256(
        normalize_title(title).encode("utf-8")
    ).hexdigest()[:24]
    return f"{year}:{digest}"


def _parse_usenix_people(
    events: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    groups: list[tuple[str, str]] = []
    author_buffer: list[str] = []
    affiliation_buffer: list[str] = []
    in_affiliation = False
    for event, value in events:
        if event == "affiliation_start":
            in_affiliation = True
        elif event == "affiliation_end":
            author_text = " ".join(" ".join(author_buffer).split())
            affiliation_text = " ".join(
                " ".join(affiliation_buffer).split()
            )
            if author_text:
                groups.append((author_text, affiliation_text))
            author_buffer = []
            affiliation_buffer = []
            in_affiliation = False
        elif in_affiliation:
            affiliation_buffer.append(value)
        else:
            author_buffer.append(value)

    authors: list[dict[str, Any]] = []
    for author_text, affiliation_text in groups:
        names = _split_author_names(author_text)
        affiliations = [
            " ".join(part.split())
            for part in affiliation_text.split(";")
            if part.strip()
        ]
        authors.extend(
            {
                "name": name,
                "affiliations": affiliations,
            }
            for name in names
        )
    return authors


def _split_author_names(value: str) -> list[str]:
    cleaned = re.sub(r"^[,;\s]+|[,;\s]+$", "", value)
    cleaned = re.sub(r"\s+(?:and|&)\s+", ",", cleaned)
    names = []
    for part in cleaned.split(","):
        name = re.sub(r"^(?:and|&)\s+", "", part.strip())
        if name:
            names.append(name)
    return names


def _usenix_cycle(url: str) -> str | None:
    match = re.search(r"/cycle(?P<cycle>\d+)-accepted-papers", url)
    if match:
        return f"Cycle {match.group('cycle')}"
    if "/technical-sessions" in url:
        return "Technical Sessions"
    return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
