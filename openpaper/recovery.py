from __future__ import annotations

import gzip
import http.client
import json
import os
import re
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from openpaper.abstracts import (
    AbstractError,
    SUPPORTED_SOURCES,
    apply_official_records,
    enrich_abstracts,
    ensure_abstract_schema,
    load_env,
    normalize_doi,
    require_api_key,
)
from openpaper.official import (
    OfficialSourceError,
    enrich_official_scope,
    fetch_proceedings_page_record,
)


ARXIV_API_ENDPOINT = "https://export.arxiv.org/api/query"
ACM_DL_ENDPOINT = "https://dl.acm.org/doi/{doi}"
S2_TITLE_MATCH_ENDPOINT = (
    "https://api.semanticscholar.org/graph/v1/paper/search/match"
)
USER_AGENT = "OpenPaper/0.2 (missing abstract recovery; local use)"
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
ATOM_NAMESPACE = "http://www.w3.org/2005/Atom"
ARXIV_NAMESPACE = "http://arxiv.org/schemas/atom"


class RecoveryError(RuntimeError):
    """Raised when a missing-abstract recovery run cannot be completed."""


def ensure_recovery_schema(connection: sqlite3.Connection) -> None:
    ensure_abstract_schema(connection)
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS abstract_recovery_runs (
            run_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            status TEXT NOT NULL,
            from_year INTEGER NOT NULL,
            to_year INTEGER NOT NULL,
            venue TEXT,
            min_retry_days INTEGER NOT NULL,
            selected INTEGER NOT NULL DEFAULT 0,
            recovered INTEGER NOT NULL DEFAULT 0,
            remaining_scope INTEGER,
            error_count INTEGER NOT NULL DEFAULT 0,
            summary_json TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_abstract_recovery_runs_started
            ON abstract_recovery_runs (started_at DESC);
        """
    )


def select_due_missing_abstracts(
    database_path: Path,
    *,
    from_year: int,
    to_year: int,
    venue: str | None = None,
    min_retry_days: int = 7,
    limit: int | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if from_year > to_year:
        raise RecoveryError(
            "from_year must be less than or equal to to_year"
        )
    if min_retry_days < 0:
        raise RecoveryError("min_retry_days must not be negative")
    if limit is not None and limit < 1:
        raise RecoveryError("limit must be a positive integer")
    current_time = now or datetime.now(timezone.utc)
    cutoff = current_time - timedelta(days=min_retry_days)

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_recovery_schema(connection)
        clauses = [
            "p.is_in_scope = 1",
            "p.year BETWEEN ? AND ?",
            "(p.abstract IS NULL OR LENGTH(TRIM(p.abstract)) = 0)",
            "(attempts.last_attempt IS NULL OR attempts.last_attempt <= ?)",
        ]
        parameters: list[Any] = [
            from_year,
            to_year,
            cutoff.isoformat(),
        ]
        if venue:
            clauses.append("UPPER(p.venue) = UPPER(?)")
            parameters.append(venue)
        query = f"""
            SELECT p.dblp_key,
                   p.title,
                   p.venue,
                   p.year,
                   p.publication_year,
                   p.doi,
                   p.document_url,
                   attempts.last_attempt
            FROM papers AS p
            LEFT JOIN (
                SELECT dblp_key, MAX(attempted_at) AS last_attempt
                FROM abstract_attempts
                GROUP BY dblp_key
            ) AS attempts
              ON attempts.dblp_key = p.dblp_key
            WHERE {' AND '.join(clauses)}
            ORDER BY p.year DESC, p.venue, p.dblp_key
        """
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        return [
            dict(row)
            for row in connection.execute(query, parameters)
        ]
    finally:
        connection.close()


def recover_missing_abstracts(
    database_path: Path,
    *,
    from_year: int,
    to_year: int,
    venue: str | None = None,
    min_retry_days: int = 7,
    limit: int | None = None,
    sources: Sequence[str] = SUPPORTED_SOURCES,
    env_path: Path = Path(".env"),
    include_official: bool = True,
    include_s2_title_match: bool = True,
    include_acm: bool = True,
    include_arxiv: bool = True,
    s2_title_delay_seconds: float = 1.05,
    acm_delay_seconds: float = 1.0,
    arxiv_delay_seconds: float = 3.1,
    report_path: Path | None = None,
    progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    unknown_sources = sorted(set(sources) - set(SUPPORTED_SOURCES))
    if unknown_sources:
        raise RecoveryError(
            f"unsupported abstract sources: {', '.join(unknown_sources)}"
        )
    if (
        s2_title_delay_seconds < 0
        or acm_delay_seconds < 0
        or arxiv_delay_seconds < 0
    ):
        raise RecoveryError("source delays must not be negative")
    started_at = datetime.now(timezone.utc)
    run_id = str(uuid.uuid4())
    selected = select_due_missing_abstracts(
        database_path,
        from_year=from_year,
        to_year=to_year,
        venue=venue,
        min_retry_days=min_retry_days,
        limit=limit,
        now=started_at,
    )
    selected_keys = [paper["dblp_key"] for paper in selected]
    before_missing = _count_scope_missing(
        database_path,
        from_year=from_year,
        to_year=to_year,
        venue=venue,
    )
    _insert_run(
        database_path,
        run_id=run_id,
        started_at=started_at.isoformat(),
        from_year=from_year,
        to_year=to_year,
        venue=venue,
        min_retry_days=min_retry_days,
        selected=len(selected),
    )

    source_reports: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    try:
        keys_by_year: dict[int, list[str]] = defaultdict(list)
        scopes: dict[tuple[str, int], list[str]] = defaultdict(list)
        for paper in selected:
            year = int(paper["year"])
            keys_by_year[year].append(str(paper["dblp_key"]))
            scopes[(str(paper["venue"]), year)].append(
                str(paper["dblp_key"])
            )

        if include_official:
            for (scope_venue, year), keys in sorted(scopes.items()):
                if not _has_missing_keys(database_path, keys):
                    continue
                _progress(
                    progress,
                    "official",
                    f"{scope_venue} {year}: retrying official sources",
                )
                try:
                    source_reports.extend(
                        enrich_official_scope(
                            database_path,
                            venue=scope_venue,
                            year=year,
                            workers=2,
                            candidate_keys=keys,
                        )
                    )
                except (AbstractError, OfficialSourceError) as exc:
                    errors.append(
                        {
                            "stage": "official",
                            "scope": f"{scope_venue} {year}",
                            "error": str(exc),
                        }
                    )

        for source in sources:
            for year, keys in sorted(keys_by_year.items(), reverse=True):
                if not _has_missing_keys(database_path, keys):
                    continue
                _progress(
                    progress,
                    "doi",
                    f"{source}: retrying {len(keys)} candidates from {year}",
                )
                try:
                    source_reports.append(
                        enrich_abstracts(
                            database_path,
                            year=year,
                            sources=(source,),
                            env_path=env_path,
                            candidate_keys=keys,
                        )
                    )
                except AbstractError as exc:
                    errors.append(
                        {
                            "stage": f"doi:{source}",
                            "scope": str(year),
                            "error": str(exc),
                        }
                    )

        if include_s2_title_match and _has_missing_keys(
            database_path,
            selected_keys,
        ):
            _progress(
                progress,
                "title-match",
                "retrying Semantic Scholar closest-title matches",
            )
            try:
                title_match_report = (
                    enrich_semantic_scholar_title_matches(
                        database_path,
                        candidate_keys=selected_keys,
                        env_path=env_path,
                        delay_seconds=s2_title_delay_seconds,
                    )
                )
                source_reports.append(title_match_report)
                errors.extend(title_match_report["fetch_errors"])
            except AbstractError as exc:
                errors.append(
                    {
                        "stage": "semantic_scholar_title_match",
                        "scope": "selected candidates",
                        "error": str(exc),
                    }
                )

        if include_acm and _has_missing_keys(database_path, selected_keys):
            _progress(
                progress,
                "acm",
                "retrying ACM Digital Library pages",
            )
            acm_report = enrich_acm_dl_abstracts(
                database_path,
                candidate_keys=selected_keys,
                delay_seconds=acm_delay_seconds,
            )
            source_reports.append(acm_report)
            errors.extend(acm_report["fetch_errors"])

        if include_arxiv and _has_missing_keys(
            database_path,
            selected_keys,
        ):
            _progress(
                progress,
                "arxiv",
                "retrying exact-title arXiv matches",
            )
            arxiv_report = enrich_arxiv_abstracts(
                database_path,
                candidate_keys=selected_keys,
                delay_seconds=arxiv_delay_seconds,
            )
            source_reports.append(arxiv_report)
            errors.extend(arxiv_report["fetch_errors"])

        recovered_keys = _recovered_keys(database_path, selected_keys)
        after_missing = _count_scope_missing(
            database_path,
            from_year=from_year,
            to_year=to_year,
            venue=venue,
        )
        completed_at = datetime.now(timezone.utc)
        status = "completed_with_errors" if errors else "completed"
        summary = {
            "schema_version": 1,
            "run_id": run_id,
            "started_at": started_at.isoformat(),
            "completed_at": completed_at.isoformat(),
            "status": status,
            "scope": {
                "from_year": from_year,
                "to_year": to_year,
                "venue": venue,
                "min_retry_days": min_retry_days,
                "limit": limit,
            },
            "sources": {
                "doi": list(sources),
                "official": include_official,
                "semantic_scholar_title_match": include_s2_title_match,
                "acm_dl": include_acm,
                "arxiv": include_arxiv,
            },
            "selected": len(selected_keys),
            "selected_keys": selected_keys,
            "recovered": len(recovered_keys),
            "recovered_keys": recovered_keys,
            "missing_before": before_missing,
            "missing_after": after_missing,
            "source_reports": source_reports,
            "errors": errors,
        }
        _finish_run(database_path, summary)
        if report_path is not None:
            _write_json(report_path, summary)
        return summary
    except Exception as exc:
        _fail_run(database_path, run_id, exc)
        raise


def enrich_acm_dl_abstracts(
    database_path: Path,
    *,
    candidate_keys: Sequence[str],
    delay_seconds: float = 1.0,
) -> dict[str, Any]:
    candidates = [
        paper
        for paper in _load_missing_candidates(
            database_path,
            candidate_keys,
        )
        if (
            (normalized := normalize_doi(paper.get("doi"))) is not None
            and normalized.startswith("10.1145/")
        )
    ]
    found = 0
    status_counts: Counter[str] = Counter()
    errors: list[dict[str, str]] = []
    for index, candidate in enumerate(candidates):
        doi = normalize_doi(candidate.get("doi")) or ""
        url = ACM_DL_ENDPOINT.format(
            doi=urllib.parse.quote(doi, safe="/")
        )
        try:
            record = fetch_proceedings_page_record(
                url,
                year=int(candidate["year"]),
                source="ACM Digital Library",
            )
            report = apply_official_records(
                database_path,
                venue=str(candidate["venue"]),
                year=int(candidate["year"]),
                source="acm_dl",
                records=[record],
                candidate_keys=[str(candidate["dblp_key"])],
            )
            found += int(report["found"])
            status_counts.update(report["status"])
        except (AbstractError, OfficialSourceError) as exc:
            errors.append(
                {
                    "stage": "acm_dl",
                    "scope": str(candidate["dblp_key"]),
                    "error": str(exc),
                }
            )
        if index + 1 < len(candidates) and delay_seconds:
            time.sleep(delay_seconds)
    return {
        "source": "acm_dl",
        "selected_missing": len(candidates),
        "found": found,
        "remaining_selected": _count_remaining_keys(
            database_path,
            [candidate["dblp_key"] for candidate in candidates],
        ),
        "status": dict(sorted(status_counts.items())),
        "fetch_errors": errors,
    }


def enrich_semantic_scholar_title_matches(
    database_path: Path,
    *,
    candidate_keys: Sequence[str],
    env_path: Path = Path(".env"),
    delay_seconds: float = 1.05,
    endpoint: str = S2_TITLE_MATCH_ENDPOINT,
) -> dict[str, Any]:
    load_env(env_path)
    api_key = require_api_key("S2_API_KEY")
    candidates = _load_missing_candidates(
        database_path,
        candidate_keys,
    )
    found = 0
    status_counts: Counter[str] = Counter()
    errors: list[dict[str, str]] = []
    for index, candidate in enumerate(candidates):
        try:
            records = fetch_semantic_scholar_title_match(
                str(candidate["title"]),
                api_key=api_key,
                endpoint=endpoint,
            )
            report = apply_official_records(
                database_path,
                venue=str(candidate["venue"]),
                year=int(candidate["year"]),
                source="semantic_scholar_title_match",
                records=records,
                candidate_keys=[str(candidate["dblp_key"])],
                year_tolerance=1,
                require_doi_compatibility=False,
            )
            found += int(report["found"])
            status_counts.update(report["status"])
        except (AbstractError, RecoveryError) as exc:
            errors.append(
                {
                    "stage": "semantic_scholar_title_match",
                    "scope": str(candidate["dblp_key"]),
                    "error": str(exc),
                }
            )
        if index + 1 < len(candidates) and delay_seconds:
            time.sleep(delay_seconds)
    return {
        "source": "semantic_scholar_title_match",
        "selected_missing": len(candidates),
        "found": found,
        "remaining_selected": _count_remaining_keys(
            database_path,
            [candidate["dblp_key"] for candidate in candidates],
        ),
        "status": dict(sorted(status_counts.items())),
        "fetch_errors": errors,
    }


def fetch_semantic_scholar_title_match(
    title: str,
    *,
    api_key: str,
    endpoint: str = S2_TITLE_MATCH_ENDPOINT,
) -> list[dict[str, Any]]:
    query = _semantic_scholar_title_query(title)
    if not query:
        return []
    parameters = urllib.parse.urlencode(
        {
            "query": query,
            "fields": (
                "title,year,abstract,externalIds,url,openAccessPdf"
            ),
        }
    )
    payload = _request_json(
        f"{endpoint}?{parameters}",
        source="Semantic Scholar title match",
        headers={"x-api-key": api_key},
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict):
        results = [data]
    elif isinstance(data, list):
        results = data
    else:
        results = []

    records: list[dict[str, Any]] = []
    for result in results[:1]:
        if not isinstance(result, dict):
            continue
        source_title = str(result.get("title") or "").strip()
        abstract = str(result.get("abstract") or "").strip()
        source_id = str(result.get("paperId") or "").strip()
        if not source_title or not abstract or not source_id:
            continue
        external_ids = result.get("externalIds")
        doi = (
            external_ids.get("DOI")
            if isinstance(external_ids, dict)
            else None
        )
        open_access_pdf = result.get("openAccessPdf")
        pdf_url = (
            open_access_pdf.get("url")
            if isinstance(open_access_pdf, dict)
            else None
        )
        records.append(
            {
                "source_id": source_id,
                "title": source_title,
                "abstract": abstract,
                "year": result.get("year"),
                "url": (
                    str(result.get("url") or "").strip()
                    or (
                        "https://www.semanticscholar.org/paper/"
                        f"{source_id}"
                    )
                ),
                "pdf_url": pdf_url,
                "doi": doi,
            }
        )
    return records


def enrich_arxiv_abstracts(
    database_path: Path,
    *,
    candidate_keys: Sequence[str],
    delay_seconds: float = 3.1,
    endpoint: str = ARXIV_API_ENDPOINT,
) -> dict[str, Any]:
    candidates = _load_missing_candidates(
        database_path,
        candidate_keys,
    )
    found = 0
    status_counts: Counter[str] = Counter()
    errors: list[dict[str, str]] = []
    for index, candidate in enumerate(candidates):
        try:
            records = fetch_arxiv_title_records(
                str(candidate["title"]),
                endpoint=endpoint,
            )
            report = apply_official_records(
                database_path,
                venue=str(candidate["venue"]),
                year=int(candidate["year"]),
                source="arxiv",
                records=records,
                candidate_keys=[str(candidate["dblp_key"])],
                year_tolerance=1,
                require_doi_compatibility=False,
            )
            found += int(report["found"])
            status_counts.update(report["status"])
        except (AbstractError, RecoveryError) as exc:
            errors.append(
                {
                    "stage": "arxiv",
                    "scope": str(candidate["dblp_key"]),
                    "error": str(exc),
                }
            )
        if index + 1 < len(candidates) and delay_seconds:
            time.sleep(delay_seconds)
    return {
        "source": "arxiv",
        "selected_missing": len(candidates),
        "found": found,
        "remaining_selected": _count_remaining_keys(
            database_path,
            [candidate["dblp_key"] for candidate in candidates],
        ),
        "status": dict(sorted(status_counts.items())),
        "fetch_errors": errors,
    }


def fetch_arxiv_title_records(
    title: str,
    *,
    endpoint: str = ARXIV_API_ENDPOINT,
) -> list[dict[str, Any]]:
    normalized_title = " ".join(title.split()).strip(" .")
    if not normalized_title:
        return []
    escaped_title = normalized_title.replace("\\", "\\\\").replace(
        '"',
        '\\"',
    )
    parameters = urllib.parse.urlencode(
        {
            "search_query": f'ti:"{escaped_title}"',
            "start": "0",
            "max_results": "5",
            "sortBy": "relevance",
            "sortOrder": "descending",
        }
    )
    payload = _request_atom(f"{endpoint}?{parameters}")
    return parse_arxiv_feed(payload)


def parse_arxiv_feed(payload: str | bytes) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise RecoveryError("arXiv returned invalid Atom XML") from exc
    records: list[dict[str, Any]] = []
    namespaces = {
        "atom": ATOM_NAMESPACE,
        "arxiv": ARXIV_NAMESPACE,
    }
    for entry in root.findall("atom:entry", namespaces):
        title = _element_text(entry.find("atom:title", namespaces))
        abstract = _element_text(entry.find("atom:summary", namespaces))
        source_url = _element_text(entry.find("atom:id", namespaces))
        published = _element_text(entry.find("atom:published", namespaces))
        if not title or not abstract or not source_url:
            continue
        try:
            year = int(published[:4]) if published else None
        except ValueError:
            year = None
        pdf_url = None
        for link in entry.findall("atom:link", namespaces):
            if (
                link.attrib.get("title") == "pdf"
                or link.attrib.get("type") == "application/pdf"
            ):
                pdf_url = link.attrib.get("href")
                break
        arxiv_id = urllib.parse.urlsplit(source_url).path.rsplit("/", 1)[-1]
        doi = _element_text(entry.find("arxiv:doi", namespaces))
        records.append(
            {
                "source_id": arxiv_id,
                "title": title,
                "abstract": abstract,
                "year": year,
                "url": source_url.replace("http://", "https://", 1),
                "pdf_url": (
                    pdf_url.replace("http://", "https://", 1)
                    if pdf_url
                    else None
                ),
                "doi": doi,
            }
        )
    return records


def _request_atom(
    url: str,
    *,
    attempts: int = 4,
    timeout: int = 60,
) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/atom+xml",
            "User-Agent": USER_AGENT,
        },
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                encoding = str(
                    response.headers.get("Content-Encoding") or ""
                ).casefold()
                if encoding == "gzip" or body.startswith(b"\x1f\x8b"):
                    body = gzip.decompress(body)
                return body
        except urllib.error.HTTPError as exc:
            if (
                exc.code not in RETRYABLE_HTTP_STATUS
                or attempt == attempts
            ):
                raise RecoveryError(
                    f"arXiv request failed with HTTP {exc.code}"
                ) from exc
            retry_after = exc.headers.get("Retry-After")
            delay = _retry_delay(attempt, retry_after)
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
        ) as exc:
            if attempt == attempts:
                raise RecoveryError(
                    f"arXiv request failed after {attempts} attempts"
                ) from exc
            delay = min(2 ** attempt, 30)
        time.sleep(delay)
    raise RecoveryError("arXiv request failed")


def _request_json(
    url: str,
    *,
    source: str,
    headers: dict[str, str] | None = None,
    attempts: int = 4,
    timeout: int = 60,
) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            **(headers or {}),
        },
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}
            if (
                exc.code not in RETRYABLE_HTTP_STATUS
                or attempt == attempts
            ):
                raise RecoveryError(
                    f"{source} request failed with HTTP {exc.code}"
                ) from exc
            retry_after = exc.headers.get("Retry-After")
            delay = _retry_delay(attempt, retry_after)
        except (
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            ConnectionError,
            http.client.HTTPException,
        ) as exc:
            if attempt == attempts:
                raise RecoveryError(
                    f"{source} request failed after {attempts} attempts"
                ) from exc
            delay = min(2 ** attempt, 30)
        time.sleep(delay)
    raise RecoveryError(f"{source} request failed")


def _semantic_scholar_title_query(title: str) -> str:
    normalized = " ".join(title.split()).strip(" .")
    normalized = re.sub(r"[-\u2010-\u2015:]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _retry_delay(attempt: int, retry_after: str | None) -> int:
    if retry_after:
        try:
            return min(max(int(retry_after), 1), 60)
        except ValueError:
            pass
    return min(2 ** attempt, 30)


def _load_missing_candidates(
    database_path: Path,
    candidate_keys: Sequence[str],
) -> list[dict[str, Any]]:
    unique_keys = tuple(dict.fromkeys(candidate_keys))
    if not unique_keys:
        return []
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        placeholders = ", ".join("?" for _ in unique_keys)
        return [
            dict(row)
            for row in connection.execute(
                f"""
                SELECT dblp_key, title, venue, year, publication_year,
                       doi, document_url
                FROM papers
                WHERE dblp_key IN ({placeholders})
                  AND is_in_scope = 1
                  AND (
                      abstract IS NULL
                      OR LENGTH(TRIM(abstract)) = 0
                  )
                ORDER BY year DESC, venue, dblp_key
                """,
                unique_keys,
            )
        ]
    finally:
        connection.close()


def _has_missing_keys(
    database_path: Path,
    candidate_keys: Sequence[str],
) -> bool:
    return _count_remaining_keys(database_path, candidate_keys) > 0


def _count_remaining_keys(
    database_path: Path,
    candidate_keys: Sequence[str],
) -> int:
    unique_keys = tuple(dict.fromkeys(candidate_keys))
    if not unique_keys:
        return 0
    connection = sqlite3.connect(database_path)
    try:
        placeholders = ", ".join("?" for _ in unique_keys)
        return int(
            connection.execute(
                f"""
                SELECT COUNT(*)
                FROM papers
                WHERE dblp_key IN ({placeholders})
                  AND (
                      abstract IS NULL
                      OR LENGTH(TRIM(abstract)) = 0
                  )
                """,
                unique_keys,
            ).fetchone()[0]
        )
    finally:
        connection.close()


def _recovered_keys(
    database_path: Path,
    candidate_keys: Sequence[str],
) -> list[str]:
    unique_keys = tuple(dict.fromkeys(candidate_keys))
    if not unique_keys:
        return []
    connection = sqlite3.connect(database_path)
    try:
        placeholders = ", ".join("?" for _ in unique_keys)
        return [
            str(row[0])
            for row in connection.execute(
                f"""
                SELECT dblp_key
                FROM papers
                WHERE dblp_key IN ({placeholders})
                  AND abstract IS NOT NULL
                  AND LENGTH(TRIM(abstract)) > 0
                ORDER BY dblp_key
                """,
                unique_keys,
            )
        ]
    finally:
        connection.close()


def _count_scope_missing(
    database_path: Path,
    *,
    from_year: int,
    to_year: int,
    venue: str | None,
) -> int:
    clauses = [
        "is_in_scope = 1",
        "year BETWEEN ? AND ?",
        "(abstract IS NULL OR LENGTH(TRIM(abstract)) = 0)",
    ]
    parameters: list[Any] = [from_year, to_year]
    if venue:
        clauses.append("UPPER(venue) = UPPER(?)")
        parameters.append(venue)
    connection = sqlite3.connect(database_path)
    try:
        return int(
            connection.execute(
                f"""
                SELECT COUNT(*)
                FROM papers
                WHERE {' AND '.join(clauses)}
                """,
                parameters,
            ).fetchone()[0]
        )
    finally:
        connection.close()


def _insert_run(
    database_path: Path,
    *,
    run_id: str,
    started_at: str,
    from_year: int,
    to_year: int,
    venue: str | None,
    min_retry_days: int,
    selected: int,
) -> None:
    connection = sqlite3.connect(database_path)
    try:
        with connection:
            ensure_recovery_schema(connection)
            connection.execute(
                """
                INSERT INTO abstract_recovery_runs (
                    run_id, started_at, status, from_year, to_year,
                    venue, min_retry_days, selected
                ) VALUES (?, ?, 'running', ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    started_at,
                    from_year,
                    to_year,
                    venue,
                    min_retry_days,
                    selected,
                ),
            )
    finally:
        connection.close()


def _finish_run(
    database_path: Path,
    summary: dict[str, Any],
) -> None:
    connection = sqlite3.connect(database_path)
    try:
        with connection:
            connection.execute(
                """
                UPDATE abstract_recovery_runs
                SET completed_at = ?,
                    status = ?,
                    recovered = ?,
                    remaining_scope = ?,
                    error_count = ?,
                    summary_json = ?
                WHERE run_id = ?
                """,
                (
                    summary["completed_at"],
                    summary["status"],
                    summary["recovered"],
                    summary["missing_after"],
                    len(summary["errors"]),
                    json.dumps(summary, ensure_ascii=False),
                    summary["run_id"],
                ),
            )
    finally:
        connection.close()


def _fail_run(
    database_path: Path,
    run_id: str,
    error: Exception,
) -> None:
    connection = sqlite3.connect(database_path)
    try:
        with connection:
            connection.execute(
                """
                UPDATE abstract_recovery_runs
                SET completed_at = ?,
                    status = 'failed',
                    error_count = 1,
                    summary_json = ?
                WHERE run_id = ?
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(
                        {"error": str(error)},
                        ensure_ascii=False,
                    ),
                    run_id,
                ),
            )
    finally:
        connection.close()


def _element_text(element: ET.Element | None) -> str | None:
    if element is None:
        return None
    value = " ".join(" ".join(element.itertext()).split())
    return value or None


def _progress(
    callback: Callable[[str, str], None] | None,
    stage: str,
    message: str,
) -> None:
    if callback is not None:
        callback(stage, message)


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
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
    finally:
        if temporary_path is not None:
            Path(temporary_path).unlink(missing_ok=True)
