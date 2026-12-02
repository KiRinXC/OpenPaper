from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from http.client import IncompleteRead
from pathlib import Path
from typing import Any, Callable, Iterable

from openpaper.venues import Venue, load_venue_config


DBLP_SPARQL_ENDPOINT = "https://sparql.dblp.org/sparql"
DBLP_SCHEMA = "https://dblp.org/rdf/schema#"
USER_AGENT = "OpenPaper/0.1 (conference metadata collection)"
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})


class DblpError(RuntimeError):
    """Raised when DBLP data cannot be fetched or validated."""


def build_year_query(venues: Iterable[Venue], year: int) -> str:
    venue_list = list(venues)
    conference_streams = _stream_values(
        venue
        for venue in venue_list
        if venue.publication_type == "conference"
    )
    journal_streams = _stream_values(
        venue
        for venue in venue_list
        if venue.publication_type == "journal"
    )
    branches = []
    if conference_streams:
        branches.append(
            f"""
  {{
    VALUES ?stream {{
      {conference_streams}
    }}
    ?paper a dblp:Inproceedings ;
           dblp:publishedInStream ?stream ;
           dblp:yearOfEvent "{year}"^^xsd:gYear ;
           dblp:title ?title ;
           dblp:yearOfPublication ?publicationYear ;
           dblp:yearOfEvent ?eventYear .
  }}"""
        )
    if journal_streams:
        branches.append(
            f"""
  {{
    VALUES ?stream {{
      {journal_streams}
    }}
    ?paper a dblp:Article ;
           dblp:publishedInStream ?stream ;
           dblp:title ?title ;
           dblp:yearOfPublication "{year}"^^xsd:gYear .
    BIND("{year}"^^xsd:gYear AS ?publicationYear)
    BIND("{year}"^^xsd:gYear AS ?eventYear)
  }}"""
        )
    if not branches:
        raise DblpError("at least one DBLP source is required")
    source_pattern = "\n  UNION\n".join(branches)
    return f"""PREFIX dblp: <{DBLP_SCHEMA}>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>

SELECT ?paper ?stream ?title ?publicationYear ?eventYear ?doi ?toc ?documentUrl
WHERE {{
{source_pattern}
  OPTIONAL {{ ?paper dblp:doi ?doi . }}
  OPTIONAL {{ ?paper dblp:listedOnTocPage ?toc . }}
  OPTIONAL {{ ?paper dblp:primaryDocumentPage ?documentUrl . }}
}}
ORDER BY ?stream ?paper
"""


def build_authors_query(venues: Iterable[Venue], year: int) -> str:
    venue_list = list(venues)
    conference_streams = _stream_values(
        venue
        for venue in venue_list
        if venue.publication_type == "conference"
    )
    journal_streams = _stream_values(
        venue
        for venue in venue_list
        if venue.publication_type == "journal"
    )
    branches = []
    if conference_streams:
        branches.append(
            f"""
  {{
    VALUES ?stream {{
      {conference_streams}
    }}
    ?paper a dblp:Inproceedings ;
           dblp:publishedInStream ?stream ;
           dblp:yearOfEvent "{year}"^^xsd:gYear .
  }}"""
        )
    if journal_streams:
        branches.append(
            f"""
  {{
    VALUES ?stream {{
      {journal_streams}
    }}
    ?paper a dblp:Article ;
           dblp:publishedInStream ?stream ;
           dblp:yearOfPublication "{year}"^^xsd:gYear .
  }}"""
        )
    if not branches:
        raise DblpError("at least one DBLP source is required")
    source_pattern = "\n  UNION\n".join(branches)
    return f"""PREFIX dblp: <{DBLP_SCHEMA}>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>

SELECT ?paper ?ordinal ?authorName ?author ?orcid
WHERE {{
{source_pattern}
  ?paper dblp:hasSignature ?signature .
  ?signature a dblp:AuthorSignature ;
             dblp:signatureOrdinal ?ordinal ;
             dblp:signatureDblpName ?authorName ;
             dblp:signatureCreator ?author .
  OPTIONAL {{ ?signature dblp:signatureOrcid ?orcid . }}
}}
ORDER BY ?paper ?ordinal
"""


def _stream_values(venues: Iterable[Venue]) -> str:
    return "\n      ".join(
        (
            "<https://dblp.org/streams/"
            f"{venue.dblp_stream_type}/{venue.dblp_slug}>"
        )
        for venue in venues
    )


def fetch_sparql_json(
    query: str,
    *,
    endpoint: str = DBLP_SPARQL_ENDPOINT,
    attempts: int = 4,
    timeout: int = 180,
) -> dict[str, Any]:
    request = urllib.request.Request(
        endpoint,
        data=query.encode("utf-8"),
        headers={
            "Accept": "application/sparql-results+json",
            "Content-Type": "application/sparql-query; charset=utf-8",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )

    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE_HTTP_STATUS or attempt == attempts:
                raise DblpError(
                    f"DBLP SPARQL request failed with HTTP {exc.code}"
                ) from exc
            retry_after = exc.headers.get("Retry-After")
            delay = _retry_delay(attempt, retry_after)
        except (
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            IncompleteRead,
        ) as exc:
            if attempt == attempts:
                raise DblpError(
                    f"DBLP SPARQL request failed after {attempts} attempts: {exc}"
                ) from exc
            delay = min(2 ** attempt, 30)
        time.sleep(delay)

    raise DblpError("DBLP SPARQL request failed")


def _retry_delay(attempt: int, retry_after: str | None) -> int:
    if retry_after:
        try:
            return min(max(int(retry_after), 1), 60)
        except ValueError:
            pass
    return min(2 ** attempt, 30)


def parse_sparql_results(
    payload: dict[str, Any],
    venues: Iterable[Venue],
) -> list[dict[str, Any]]:
    venue_by_stream = {
        (
            "https://dblp.org/streams/"
            f"{venue.dblp_stream_type}/{venue.dblp_slug}"
        ): venue
        for venue in venues
    }
    try:
        bindings = payload["results"]["bindings"]
    except (KeyError, TypeError) as exc:
        raise DblpError("DBLP response is missing results.bindings") from exc
    if not isinstance(bindings, list):
        raise DblpError("DBLP results.bindings must be an array")

    records_by_key: dict[str, dict[str, Any]] = {}
    for position, binding in enumerate(bindings):
        try:
            paper_url = _binding_value(binding, "paper")
            stream_url = _binding_value(binding, "stream")
            title = _binding_value(binding, "title").strip()
            publication_year = int(
                _binding_value(binding, "publicationYear")
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise DblpError(
                f"invalid required field in DBLP result row {position}"
            ) from exc

        venue = venue_by_stream.get(stream_url)
        if venue is None:
            raise DblpError(
                f"DBLP returned an unconfigured stream: {stream_url}"
            )
        if not title:
            raise DblpError(f"DBLP result row {position} has an empty title")

        key_prefix = "https://dblp.org/rec/"
        if not paper_url.startswith(key_prefix):
            raise DblpError(f"unexpected DBLP paper URI: {paper_url}")
        dblp_key = paper_url.removeprefix(key_prefix)

        event_year_value = _optional_binding_value(binding, "eventYear")
        event_year = (
            int(event_year_value)
            if event_year_value is not None
            else publication_year
        )
        toc_url = _optional_binding_value(binding, "toc")
        is_in_scope, scope_reason = _classify_record_scope(
            venue,
            title=title,
            toc_url=toc_url,
            year=event_year,
        )
        record = {
            "dblp_key": dblp_key,
            "title": title,
            "venue": venue.acronym,
            "venue_name": venue.name,
            "area": venue.area,
            "tier": venue.tier,
            "publication_type": venue.publication_type,
            "year": event_year,
            "publication_year": publication_year,
            "event_year": (
                int(event_year_value)
                if event_year_value is not None
                else None
            ),
            "doi": _normalize_doi(_optional_binding_value(binding, "doi")),
            "dblp_url": paper_url,
            "toc_url": toc_url,
            "document_url": _optional_binding_value(binding, "documentUrl"),
            "abstract": None,
            "abstract_source": None,
            "metadata_source": "dblp",
            "is_in_scope": int(is_in_scope),
            "scope_reason": scope_reason,
        }

        existing = records_by_key.get(dblp_key)
        if existing is None:
            records_by_key[dblp_key] = record
        else:
            _merge_duplicate(existing, record)

    return sorted(
        records_by_key.values(),
        key=lambda item: (
            item["year"],
            item["venue"].casefold(),
            item["dblp_key"],
        ),
    )


def _binding_value(binding: dict[str, Any], field: str) -> str:
    value = binding[field]["value"]
    if not isinstance(value, str):
        raise TypeError(f"{field} is not text")
    return value


def _optional_binding_value(
    binding: dict[str, Any],
    field: str,
) -> str | None:
    try:
        return _binding_value(binding, field)
    except KeyError:
        return None


def _normalize_doi(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if normalized.casefold().startswith(prefix):
            normalized = normalized[len(prefix) :]
            break
    return normalized or None


def _is_front_matter_title(title: str) -> bool:
    return _non_research_title_reason(title) == "front_matter"


def _classify_record_scope(
    venue: Venue,
    *,
    title: str,
    toc_url: str | None,
    year: int,
) -> tuple[bool, str]:
    content_reason = _non_research_title_reason(title)
    if content_reason is not None:
        return False, content_reason
    if venue.is_in_scope(toc_url, year):
        return True, "main_proceedings"
    return False, "associated_proceedings"


def _non_research_title_reason(
    title: str,
) -> str | None:
    normalized = " ".join(title.strip().casefold().rstrip(".").split())
    if normalized in {
        "preface",
        "table of contents",
    }:
        return "front_matter"
    if normalized.startswith("message from the ") and re.search(
        r"\bchairs?\b",
        normalized,
    ):
        return "front_matter"
    if _is_workshop_overview_title(title):
        return "workshop_overview"
    if normalized.startswith("keynote:") or re.search(
        r"\(keynote(?: address)?\)$",
        normalized,
    ):
        return "keynote"
    if normalized.startswith(("tutorial:", "tutorial-")):
        return "tutorial"
    if "doctoral symposium" in normalized:
        return "doctoral_symposium"
    if "(abstract reprint)" in normalized:
        return "abstract_reprint"
    return None


def _is_workshop_overview_title(title: str) -> bool:
    """Recognize an event overview without rejecting research about workshops."""
    raw = " ".join(title.strip().rstrip(".").split())
    normalized = raw.casefold()
    edition = (
        r"(?:\d+(?:st|nd|rd|th)|first|second|third|fourth|"
        r"fifth|sixth|seventh|eighth|ninth|tenth)"
    )
    organizer = r"(?:(?:acm|ieee|international|joint|acm\s+ccs)\s+)*"
    if re.match(
        rf"^(?:the\s+)?{edition}\s+{organizer}workshop\b",
        normalized,
    ):
        return True
    if re.match(r"^workshop\b", normalized):
        return True
    if re.match(
        (
            r"^[A-Za-z0-9][A-Za-z0-9&+.-]{1,24}\s*['’]?"
            r"\d{2,4}\s*[:\-–—]\s*.*\bworkshop\b"
        ),
        raw,
        re.IGNORECASE,
    ):
        return True
    acronym_prefix = re.match(
        r"^([A-Z][A-Z0-9&+.-]{1,15})\s*:\s*(.*)$",
        raw,
    )
    return bool(
        acronym_prefix
        and re.match(
            (
                rf"^(?:the\s+)?(?:{edition}\s+)?{organizer}"
                rf"(?:{edition}\s+)?workshop\b"
            ),
            acronym_prefix.group(2),
            re.IGNORECASE,
        )
    )


def _merge_duplicate(
    existing: dict[str, Any],
    incoming: dict[str, Any],
) -> None:
    required = (
        "dblp_key",
        "title",
        "venue",
        "publication_year",
        "dblp_url",
    )
    for field in required:
        if existing[field] != incoming[field]:
            raise DblpError(
                f"conflicting {field} values for {existing['dblp_key']}"
            )

    for field in ("event_year", "doi", "toc_url", "document_url"):
        if existing[field] is None:
            existing[field] = incoming[field]
        elif incoming[field] is not None and existing[field] != incoming[field]:
            existing[field] = min(str(existing[field]), str(incoming[field]))


def fetch_year(
    venues: list[Venue],
    year: int,
    *,
    endpoint: str = DBLP_SPARQL_ENDPOINT,
) -> list[dict[str, Any]]:
    payload = fetch_sparql_json(
        build_year_query(venues, year),
        endpoint=endpoint,
    )
    return parse_sparql_results(payload, venues)


def parse_author_results(
    payload: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    try:
        bindings = payload["results"]["bindings"]
    except (KeyError, TypeError) as exc:
        raise DblpError("DBLP response is missing results.bindings") from exc
    if not isinstance(bindings, list):
        raise DblpError("DBLP results.bindings must be an array")

    authors_by_paper: dict[str, dict[int, dict[str, Any]]] = {}
    key_prefix = "https://dblp.org/rec/"
    pid_prefix = "https://dblp.org/pid/"
    for position, binding in enumerate(bindings):
        try:
            paper_url = _binding_value(binding, "paper")
            ordinal = int(_binding_value(binding, "ordinal"))
            author_name = _binding_value(binding, "authorName").strip()
            author_url = _binding_value(binding, "author")
        except (KeyError, TypeError, ValueError) as exc:
            raise DblpError(
                f"invalid author field in DBLP result row {position}"
            ) from exc
        if not paper_url.startswith(key_prefix):
            raise DblpError(f"unexpected DBLP paper URI: {paper_url}")
        if ordinal < 1 or not author_name:
            raise DblpError(
                f"invalid author ordinal or name in row {position}"
            )

        dblp_key = paper_url.removeprefix(key_prefix)
        dblp_pid = (
            author_url.removeprefix(pid_prefix)
            if author_url.startswith(pid_prefix)
            else author_url
        )
        orcid = _normalize_orcid(
            _optional_binding_value(binding, "orcid")
        )
        author = {
            "position": ordinal,
            "name": author_name,
            "dblp_pid": dblp_pid,
            "orcid": orcid,
        }
        paper_authors = authors_by_paper.setdefault(dblp_key, {})
        existing = paper_authors.get(ordinal)
        if existing is None:
            paper_authors[ordinal] = author
        elif existing != author:
            if (
                existing["dblp_pid"] != author["dblp_pid"]
                or existing["name"] != author["name"]
            ):
                raise DblpError(
                    f"conflicting author signature for {dblp_key} "
                    f"at position {ordinal}"
                )
            if existing["orcid"] is None:
                existing["orcid"] = author["orcid"]
            elif (
                author["orcid"] is not None
                and existing["orcid"] != author["orcid"]
            ):
                raise DblpError(
                    f"conflicting author ORCID for {dblp_key} "
                    f"at position {ordinal}"
                )

    result: dict[str, list[dict[str, Any]]] = {}
    for dblp_key, authors_by_position in authors_by_paper.items():
        positions = sorted(authors_by_position)
        if positions != list(range(1, len(positions) + 1)):
            raise DblpError(
                f"non-contiguous author positions for {dblp_key}"
            )
        result[dblp_key] = [
            authors_by_position[position]
            for position in positions
        ]
    return result


def _normalize_orcid(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    for prefix in ("https://orcid.org/", "http://orcid.org/", "orcid:"):
        if normalized.casefold().startswith(prefix):
            normalized = normalized[len(prefix) :]
            break
    return normalized or None


def fetch_year_authors(
    venues: list[Venue],
    year: int,
    *,
    endpoint: str = DBLP_SPARQL_ENDPOINT,
) -> dict[str, list[dict[str, Any]]]:
    payload = fetch_sparql_json(
        build_authors_query(venues, year),
        endpoint=endpoint,
    )
    return parse_author_results(payload)


def collect_dblp_papers(
    config_path: Path,
    *,
    from_year: int,
    to_year: int,
    output_path: Path,
    sqlite_path: Path,
    summary_path: Path,
    partitions_dir: Path,
    endpoint: str = DBLP_SPARQL_ENDPOINT,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    if from_year > to_year:
        raise DblpError("from_year must be less than or equal to to_year")
    if from_year < 1900 or to_year > 2200:
        raise DblpError("year range must be between 1900 and 2200")

    _, venues = load_venue_config(config_path)
    all_records: list[dict[str, Any]] = []
    for year in range(from_year, to_year + 1):
        records = fetch_year(venues, year, endpoint=endpoint)
        _write_jsonl(partitions_dir / f"{year}.jsonl", records)
        all_records.extend(records)
        if progress is not None:
            progress(year, len(records))

    all_records.sort(
        key=lambda item: (
            item["year"],
            item["venue"].casefold(),
            item["dblp_key"],
        )
    )
    duplicate_keys = [
        key
        for key, count in Counter(
            record["dblp_key"] for record in all_records
        ).items()
        if count > 1
    ]
    if duplicate_keys:
        raise DblpError(
            f"duplicate DBLP keys across year partitions: {duplicate_keys[0]}"
        )

    _write_jsonl(output_path, all_records)
    upsert_sqlite(sqlite_path, all_records)
    summary = build_summary(
        all_records,
        venues,
        from_year=from_year,
        to_year=to_year,
        endpoint=endpoint,
        output_path=output_path,
        sqlite_path=sqlite_path,
    )
    _write_json(summary_path, summary)
    return summary


def build_summary(
    records: list[dict[str, Any]],
    venues: list[Venue],
    *,
    from_year: int,
    to_year: int,
    endpoint: str,
    output_path: Path,
    sqlite_path: Path,
) -> dict[str, Any]:
    years = list(range(from_year, to_year + 1))
    counts = {
        venue.acronym: {
            str(year): 0
            for year in years
        }
        for venue in venues
    }
    for record in records:
        counts[record["venue"]][str(record["year"])] += 1

    field_completeness = {}
    for field in ("doi", "toc_url", "document_url"):
        present = sum(record[field] is not None for record in records)
        field_completeness[field] = {
            "present": present,
            "missing": len(records) - present,
            "ratio": round(present / len(records), 6) if records else 0,
        }

    current_year = datetime.now().year
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "name": "DBLP",
            "endpoint": endpoint,
            "scope": "Inproceedings records by event year",
        },
        "range": {
            "from_year": from_year,
            "to_year": to_year,
            "current_year_may_be_incomplete": to_year >= current_year,
        },
        "outputs": {
            "jsonl": output_path.as_posix(),
            "sqlite": sqlite_path.as_posix(),
        },
        "total_records": len(records),
        "records_by_area": dict(
            sorted(Counter(record["area"] for record in records).items())
        ),
        "records_by_venue": dict(
            sorted(Counter(record["venue"] for record in records).items())
        ),
        "records_by_year": {
            str(year): sum(
                record["year"] == year for record in records
            )
            for year in years
        },
        "records_by_venue_and_year": counts,
        "metadata_completeness": field_completeness,
        "empty_venue_years": [
            {"venue": venue.acronym, "year": year}
            for venue in venues
            for year in years
            if counts[venue.acronym][str(year)] == 0
        ],
    }


def _write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    serialized = "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        for record in records
    )
    _atomic_write_text(path, serialized)


def _write_json(path: Path, value: dict[str, Any]) -> None:
    serialized = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(path, serialized)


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


def upsert_sqlite(
    path: Path,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS papers (
                    dblp_key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    venue TEXT NOT NULL,
                    venue_name TEXT NOT NULL,
                    area TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    publication_year INTEGER NOT NULL,
                    event_year INTEGER,
                    doi TEXT,
                    doi_source TEXT,
                    dblp_url TEXT NOT NULL,
                    toc_url TEXT,
                    document_url TEXT,
                    pdf_url TEXT,
                    track TEXT,
                    publication_type TEXT NOT NULL DEFAULT 'conference',
                    is_in_scope INTEGER NOT NULL DEFAULT 1,
                    scope_reason TEXT NOT NULL DEFAULT 'main_proceedings',
                    abstract TEXT,
                    abstract_source TEXT,
                    metadata_source TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_papers_venue_year
                    ON papers (venue, publication_year);
                CREATE INDEX IF NOT EXISTS idx_papers_doi
                    ON papers (doi);
                """
            )
            existing_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(papers)")
            }
            metadata_additions = {
                "doi_source": "TEXT",
                "pdf_url": "TEXT",
                "track": "TEXT",
                "publication_type": (
                    "TEXT NOT NULL DEFAULT 'conference'"
                ),
                "is_in_scope": "INTEGER NOT NULL DEFAULT 1",
                "scope_reason": (
                    "TEXT NOT NULL DEFAULT 'main_proceedings'"
                ),
            }
            for name, declaration in metadata_additions.items():
                if name not in existing_columns:
                    connection.execute(
                        f"ALTER TABLE papers ADD COLUMN {name} {declaration}"
                    )
            from openpaper.publications import (
                finalize_dblp_records,
                prepare_dblp_records,
            )

            from openpaper.activity import ensure_activity_schema

            ensure_activity_schema(connection)
            prepared, report = prepare_dblp_records(connection, records)
            updated_at = datetime.now(timezone.utc).isoformat()
            connection.executemany(
                """
                INSERT INTO papers (
                    dblp_key, paper_id, dblp_record_key,
                    title, venue, venue_name, area, tier, year,
                    publication_year, event_year, doi, doi_source, dblp_url,
                    toc_url, document_url, publication_type,
                    is_in_scope, scope_reason, record_type, bibliographic_year, publication_venue,
                    abstract, abstract_source, metadata_source,
                    publication_status, first_seen_at, last_seen_at,
                    updated_at
                ) VALUES (
                    :dblp_key, :paper_id, :dblp_record_key,
                    :title, :venue, :venue_name, :area, :tier, :year,
                    :publication_year, :event_year, :doi, :doi_source,
                    :dblp_url, :toc_url, :document_url, :publication_type,
                    :is_in_scope,
                    :scope_reason, :record_type, :bibliographic_year, :publication_venue, :abstract, :abstract_source,
                    :metadata_source, :publication_status,
                    :first_seen_at, :last_seen_at, :updated_at
                )
                ON CONFLICT(dblp_key) DO UPDATE SET
                    paper_id = COALESCE(papers.paper_id, excluded.paper_id),
                    dblp_record_key = excluded.dblp_record_key,
                    title = excluded.title,
                    venue = excluded.venue,
                    venue_name = excluded.venue_name,
                    area = excluded.area,
                    tier = excluded.tier,
                    year = excluded.year,
                    publication_year = excluded.publication_year,
                    event_year = excluded.event_year,
                    doi = COALESCE(excluded.doi, papers.doi),
                    doi_source = CASE
                        WHEN excluded.doi IS NOT NULL THEN 'dblp'
                        ELSE papers.doi_source
                    END,
                    dblp_url = excluded.dblp_url,
                    toc_url = excluded.toc_url,
                    document_url = COALESCE(
                        excluded.document_url,
                        papers.document_url
                    ),
                    publication_type = excluded.publication_type,
                    is_in_scope = excluded.is_in_scope,
                    scope_reason = excluded.scope_reason,
                    record_type = excluded.record_type,
                    bibliographic_year = excluded.bibliographic_year,
                    publication_venue = COALESCE(excluded.publication_venue, papers.publication_venue),
                    metadata_source = excluded.metadata_source,
                    publication_status = 'published',
                    first_seen_at = COALESCE(
                        papers.first_seen_at,
                        excluded.first_seen_at
                    ),
                    last_seen_at = excluded.last_seen_at,
                    updated_at = excluded.updated_at
                """,
                [
                    {
                        **record,
                        "doi_source": (
                            "dblp" if record.get("doi") else None
                        ),
                        "publication_type": record.get(
                            "publication_type",
                            "conference",
                        ),
                        "is_in_scope": int(
                            record.get("is_in_scope", 1)
                        ),
                        "scope_reason": record.get(
                            "scope_reason",
                            "main_proceedings",
                        ),
                        "updated_at": updated_at,
                    }
                    for record in prepared
                ],
            )
            finalize_dblp_records(connection, prepared)
        return report
    finally:
        connection.close()


def classify_paper_scope(
    config_path: Path,
    database_path: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not database_path.exists():
        raise DblpError(f"paper database does not exist: {database_path}")
    _, venues = load_venue_config(config_path)
    venue_by_acronym = {venue.acronym: venue for venue in venues}
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        existing_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(papers)")
        }
        with connection:
            if "is_in_scope" not in existing_columns:
                connection.execute(
                    """
                    ALTER TABLE papers ADD COLUMN is_in_scope
                    INTEGER NOT NULL DEFAULT 1
                    """
                )
            if "scope_reason" not in existing_columns:
                connection.execute(
                    """
                    ALTER TABLE papers ADD COLUMN scope_reason
                    TEXT NOT NULL DEFAULT 'main_proceedings'
                    """
                )
            rows = connection.execute(
                """
                SELECT *
                FROM papers
                ORDER BY dblp_key
                """
            ).fetchall()
            updates = []
            counts: Counter[str] = Counter()
            counts_by_venue: dict[str, Counter[str]] = {}
            changed_records = 0
            for row in rows:
                venue = venue_by_acronym.get(row["venue"])
                provisional = "publication_status" in row.keys() and row["publication_status"] == "provisional"
                if venue is None or provisional:
                    # Official accepted papers do not yet have a DBLP TOC.
                    is_in_scope, scope_reason = row["is_in_scope"], row["scope_reason"]
                else:
                    is_in_scope, scope_reason = _classify_record_scope(venue, title=row["title"], toc_url=row["toc_url"], year=int(row["year"]))
                if "record_type" in row.keys():
                    from openpaper.catalog import classified_record
                    classified = classified_record(connection, {**dict(row), "is_in_scope":int(is_in_scope), "scope_reason":scope_reason})
                    is_in_scope, scope_reason = classified["is_in_scope"], classified["scope_reason"]
                counts[scope_reason] += 1
                counts_by_venue.setdefault(
                    row["venue"],
                    Counter(),
                )[scope_reason] += 1
                if (
                    int(row["is_in_scope"]) != int(is_in_scope)
                    or row["scope_reason"] != scope_reason
                ):
                    changed_records += 1
                updates.append(
                    (
                        int(is_in_scope),
                        scope_reason,
                        row["dblp_key"],
                    )
                )
            if not dry_run:
                connection.executemany(
                    """
                    UPDATE papers
                    SET is_in_scope = ?, scope_reason = ?
                    WHERE dblp_key = ?
                    """,
                    updates,
                )
        serialized_counts = {
            reason: counts[reason]
            for reason in sorted(counts)
        }
        serialized_venue_counts = {
            venue: {
                reason: venue_counts[reason]
                for reason in sorted(venue_counts)
            }
            for venue, venue_counts in sorted(counts_by_venue.items())
        }
        return {
            "schema_version": 1,
            "rules_version": 2,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "total_records": len(rows),
            "changed_records": changed_records,
            "dry_run": dry_run,
            "scope_counts": serialized_counts,
            "scope_counts_by_venue": serialized_venue_counts,
            "excluded_records": sum(
                count
                for reason, count in serialized_counts.items()
                if reason != "main_proceedings"
            ),
        }
    finally:
        connection.close()


def upsert_authors(
    path: Path,
    authors_by_paper: dict[str, list[dict[str, Any]]],
) -> None:
    if not path.exists():
        raise DblpError(f"paper database does not exist: {path}")
    connection = sqlite3.connect(path)
    try:
        with connection:
            ensure_author_schema(connection)

            for dblp_key, authors in authors_by_paper.items():
                if not connection.execute(
                    "SELECT 1 FROM papers WHERE dblp_key = ?",
                    (dblp_key,),
                ).fetchone():
                    from openpaper.admission import excluded_identity
                    from openpaper.catalog import resolve_paper_id, table_exists
                    if table_exists(connection, "ingestion_exclusions") and excluded_identity(connection, "dblp", dblp_key):
                        continue
                    if table_exists(connection, "paper_id_aliases") and resolve_paper_id(connection, dblp_key):
                        continue  # obsolete merged identity; keep canonical authors
                    if table_exists(connection, "metadata_merge_reviews") and connection.execute("SELECT 1 FROM metadata_merge_reviews WHERE source='dblp' AND external_id=? AND status='pending'", (dblp_key,)).fetchone():
                        continue
                    raise DblpError(
                        f"author data references an unknown paper: {dblp_key}"
                    )
                connection.execute(
                    "DELETE FROM paper_authors WHERE dblp_key = ?",
                    (dblp_key,),
                )
                for author in authors:
                    connection.execute(
                        """
                        INSERT INTO authors (dblp_pid, name, orcid)
                        VALUES (?, ?, ?)
                        ON CONFLICT(dblp_pid) DO UPDATE SET
                            name = excluded.name,
                            orcid = COALESCE(excluded.orcid, authors.orcid)
                        """,
                        (
                            author["dblp_pid"],
                            author["name"],
                            author["orcid"],
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO paper_authors (
                            dblp_key, position, dblp_pid, name, orcid
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            dblp_key,
                            author["position"],
                            author["dblp_pid"],
                            author["name"],
                            author["orcid"],
                        ),
                    )
                connection.execute(
                    """
                    UPDATE papers
                    SET authors_json = ?, author_names = ?
                    WHERE dblp_key = ?
                    """,
                    (
                        json.dumps(
                            authors,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                        ", ".join(author["name"] for author in authors),
                        dblp_key,
                    ),
                )
    finally:
        connection.close()


def ensure_author_schema(connection: sqlite3.Connection) -> None:
    existing_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(papers)")
    }
    if not existing_columns:
        raise DblpError("database does not contain a papers table")
    if "authors_json" not in existing_columns:
        connection.execute(
            "ALTER TABLE papers ADD COLUMN authors_json TEXT"
        )
    if "author_names" not in existing_columns:
        connection.execute(
            "ALTER TABLE papers ADD COLUMN author_names TEXT"
        )
    from openpaper.activity import ensure_activity_schema

    ensure_activity_schema(connection)
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS authors (
            dblp_pid TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            orcid TEXT
        );
        CREATE TABLE IF NOT EXISTS paper_authors (
            dblp_key TEXT NOT NULL,
            position INTEGER NOT NULL,
            dblp_pid TEXT NOT NULL,
            name TEXT NOT NULL,
            orcid TEXT,
            PRIMARY KEY (dblp_key, position),
            FOREIGN KEY (dblp_key) REFERENCES papers(dblp_key),
            FOREIGN KEY (dblp_pid) REFERENCES authors(dblp_pid)
        );
        CREATE INDEX IF NOT EXISTS idx_paper_authors_pid
            ON paper_authors (dblp_pid);
        CREATE INDEX IF NOT EXISTS idx_paper_authors_name_nocase
            ON paper_authors (name COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_papers_author_names
            ON papers (author_names);
        """
    )


def collect_dblp_authors(
    config_path: Path,
    database_path: Path,
    *,
    from_year: int,
    to_year: int,
    endpoint: str = DBLP_SPARQL_ENDPOINT,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    if from_year > to_year:
        raise DblpError("from_year must be less than or equal to to_year")
    _, venues = load_venue_config(config_path)
    totals: dict[str, dict[str, int]] = {}
    for year in range(from_year, to_year + 1):
        authors_by_paper = fetch_year_authors(
            venues,
            year,
            endpoint=endpoint,
        )
        paper_count = len(authors_by_paper)
        signature_count = sum(
            len(authors)
            for authors in authors_by_paper.values()
        )
        upsert_authors(database_path, authors_by_paper)
        totals[str(year)] = {
            "papers": paper_count,
            "author_signatures": signature_count,
        }
        if progress is not None:
            progress(year, paper_count, signature_count)
    return {
        "from_year": from_year,
        "to_year": to_year,
        "years": totals,
        "papers": sum(item["papers"] for item in totals.values()),
        "author_signatures": sum(
            item["author_signatures"] for item in totals.values()
        ),
    }


def _upsert_sqlite(
    path: Path,
    records: list[dict[str, Any]],
) -> None:
    """Backward-compatible private alias for earlier callers."""
    upsert_sqlite(path, records)
