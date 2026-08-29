from __future__ import annotations

import html
import gzip
import http.client
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Sequence

from openpaper.abstracts import (
    AbstractError,
    apply_official_records,
    normalize_title,
    title_similarity,
)
from openpaper.venues import canonicalize_venue_acronym


PMLR_VOLUMES = {
    2020: 119,
    2021: 139,
    2022: 162,
    2023: 202,
    2024: 235,
    2025: 267,
}
PMLR_BIB_URL = (
    "https://proceedings.mlr.press/v{volume}/assets/bib/bibliography.bib"
)
PMLR_VOLUME_PATTERN = re.compile(
    r"https?://proceedings\.mlr\.press/v(?P<volume>\d+)/",
    flags=re.IGNORECASE,
)
USER_AGENT = "OpenPaper/0.1 (official proceedings metadata collection)"
NEURIPS_PAGE_HOSTS = frozenset(
    {
        "papers.nips.cc",
        "proceedings.neurips.cc",
        "datasets-benchmarks-proceedings.neurips.cc",
        "neurips.cc",
        "www.neurips.cc",
    }
)


class OfficialSourceError(AbstractError):
    """Raised when official proceedings data cannot be parsed safely."""


OFFICIAL_VENUES = (
    "ICML",
    "ICLR",
    "AAAI",
    "USENIX Security",
    "NDSS",
    "NeurIPS",
)


def fetch_pmlr_icml_records(
    year: int,
    *,
    url_template: str = PMLR_BIB_URL,
) -> list[dict[str, Any]]:
    volume = PMLR_VOLUMES.get(year)
    if volume is None:
        raise OfficialSourceError(
            f"no PMLR ICML volume is configured for {year}"
        )
    return fetch_pmlr_volume_records(
        volume,
        year=year,
        url_template=url_template,
    )


def fetch_pmlr_volume_records(
    volume: int,
    *,
    year: int,
    url_template: str = PMLR_BIB_URL,
) -> list[dict[str, Any]]:
    url = url_template.format(volume=volume)
    text = _request_text(url, source="PMLR")
    entries = parse_bibtex(text)
    records_by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        fields = entry["fields"]
        title = _clean_bibtex_text(fields.get("title"))
        abstract = _clean_bibtex_text(fields.get("abstract"))
        entry_year = _clean_bibtex_text(fields.get("year"))
        if not title or not abstract:
            continue
        if entry_year and int(entry_year) != year:
            continue
        record = {
            "source_id": entry["key"],
            "title": title,
            "abstract": abstract,
            "authors": _parse_bibtex_authors(fields.get("author")),
            "year": year,
            "url": _clean_bibtex_text(fields.get("url"))
            or f"https://proceedings.mlr.press/v{volume}/",
            "pdf_url": _clean_bibtex_text(fields.get("pdf")),
        }
        existing = records_by_id.get(entry["key"])
        if existing is not None and existing != record:
            raise OfficialSourceError(
                f"PMLR volume {volume} contains conflicting records "
                f"for {entry['key']}"
            )
        records_by_id[entry["key"]] = record
    records = list(records_by_id.values())
    if not records:
        raise OfficialSourceError(
            f"PMLR volume {volume} returned no abstract records"
        )
    return records


def enrich_icml_from_pmlr(
    database_path: Path,
    *,
    year: int,
) -> dict[str, Any]:
    volumes = discover_pmlr_volumes(
        database_path,
        venue="ICML",
        year=year,
    )
    records = []
    for volume in volumes:
        records.extend(
            fetch_pmlr_volume_records(volume, year=year)
        )
    report = apply_official_records(
        database_path,
        venue="ICML",
        year=year,
        source="pmlr",
        records=records,
    )
    report["volumes"] = volumes
    return report


def discover_pmlr_volumes(
    database_path: Path,
    *,
    venue: str,
    year: int,
) -> list[int]:
    configured_volume = (
        PMLR_VOLUMES.get(year) if venue == "ICML" else None
    )
    volumes = (
        {configured_volume}
        if configured_volume is not None
        else set()
    )
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT document_url
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND document_url LIKE '%proceedings.mlr.press/v%'
            """,
            (venue, year),
        ).fetchall()
    finally:
        connection.close()
    for (document_url,) in rows:
        match = PMLR_VOLUME_PATTERN.search(str(document_url or ""))
        if match:
            volumes.add(int(match.group("volume")))
    if not volumes:
        raise OfficialSourceError(
            f"no PMLR volume discovered for {venue} {year}"
        )
    return sorted(volumes)


def enrich_official_scope(
    database_path: Path,
    *,
    venue: str,
    year: int,
    workers: int = 16,
    candidate_keys: Sequence[str] | None = None,
    progress: Callable[[int, int, int], None] | None = None,
) -> list[dict[str, Any]]:
    venue = (
        canonicalize_venue_acronym(venue, OFFICIAL_VENUES)
        or venue.strip()
    )
    if venue == "ICML":
        reports = []
        icml_page_report = enrich_direct_official_pages(
            database_path,
            venue=venue,
            year=year,
            source="icml",
            hosts={"icml.cc"},
            workers=workers,
            candidate_keys=candidate_keys,
            progress=progress,
        )
        if icml_page_report["selected_missing"]:
            reports.append(icml_page_report)
        if year not in PMLR_VOLUMES:
            return reports
        reports.append(enrich_icml_from_pmlr(database_path, year=year))
        pmlr_page_report = enrich_pmlr_from_pages(
            database_path,
            venue=venue,
            year=year,
            workers=workers,
            candidate_keys=candidate_keys,
            progress=progress,
        )
        if pmlr_page_report["selected_missing"]:
            reports.append(pmlr_page_report)
        return reports
    if venue == "ICLR" and year >= 2024:
        return [
            enrich_iclr_from_index(
                database_path,
                year=year,
                workers=workers,
                progress=progress,
            )
        ]
    if venue == "ICLR" and year in {2020, 2021, 2022, 2023}:
        return [
            enrich_iclr_from_openreview(
                database_path,
                year=year,
                progress=progress,
            )
        ]
    if venue == "AAAI":
        return [
            enrich_direct_official_pages(
                database_path,
                venue=venue,
                year=year,
                source="aaai",
                hosts={"ojs.aaai.org", "doi.org"},
                workers=workers,
                candidate_keys=candidate_keys,
                progress=progress,
            )
        ]
    if venue == "USENIX Security":
        return [
            enrich_direct_official_pages(
                database_path,
                venue=venue,
                year=year,
                source="usenix",
                hosts={"www.usenix.org"},
                workers=workers,
                candidate_keys=candidate_keys,
                progress=progress,
            )
        ]
    if venue == "NDSS":
        return [
            enrich_direct_official_pages(
                database_path,
                venue=venue,
                year=year,
                source="ndss",
                hosts={"www.ndss-symposium.org"},
                workers=workers,
                candidate_keys=candidate_keys,
                progress=progress,
            )
        ]
    if venue == "NeurIPS":
        reports = []
        volumes = _discover_optional_pmlr_volumes(
            database_path,
            venue=venue,
            year=year,
        )
        if volumes:
            records = []
            volume_errors = []
            for volume in volumes:
                try:
                    records.extend(
                        fetch_pmlr_volume_records(volume, year=year)
                    )
                except OfficialSourceError as exc:
                    volume_errors.append(
                        {
                            "volume": volume,
                            "error": str(exc),
                        }
                    )
            if records:
                pmlr_report = apply_official_records(
                    database_path,
                    venue=venue,
                    year=year,
                    source="pmlr",
                    records=records,
                )
                pmlr_report["volumes"] = volumes
                pmlr_report["fetch_errors"] = volume_errors
                reports.append(pmlr_report)
            elif volume_errors:
                reports.append(
                    {
                        "source": "pmlr",
                        "venue": venue,
                        "year": year,
                        "official_records": 0,
                        "selected_missing": 0,
                        "found": 0,
                        "remaining": _count_missing(
                            database_path,
                            venue=venue,
                            year=year,
                        ),
                        "status": {"error": len(volume_errors)},
                        "volumes": volumes,
                        "fetch_errors": volume_errors,
                    }
                )
        pmlr_page_report = enrich_pmlr_from_pages(
            database_path,
            venue=venue,
            year=year,
            workers=workers,
            progress=progress,
        )
        if pmlr_page_report["selected_missing"]:
            reports.append(pmlr_page_report)
        reports.append(
            enrich_neurips_from_pages(
                database_path,
                year=year,
                workers=workers,
                progress=progress,
            )
        )
        return reports
    return []


def collect_official_abstracts(
    database_path: Path,
    *,
    venue: str,
    from_year: int,
    to_year: int,
    workers: int = 16,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    if from_year > to_year:
        raise OfficialSourceError(
            "from_year must be less than or equal to to_year"
        )
    venue = (
        canonicalize_venue_acronym(venue, OFFICIAL_VENUES)
        or venue.strip()
    )
    reports = []
    for year in range(from_year, to_year + 1):
        reports.extend(
            enrich_official_scope(
                database_path,
                venue=venue,
                year=year,
                workers=workers,
                progress=progress,
            )
        )
    return {
        "venue": venue,
        "from_year": from_year,
        "to_year": to_year,
        "runs": reports,
        "found": sum(report["found"] for report in reports),
        "remaining": (
            reports[-1]["remaining"]
            if len(reports) == 1
            else None
        ),
    }


def enrich_pmlr_from_pages(
    database_path: Path,
    *,
    venue: str,
    year: int,
    workers: int = 16,
    batch_size: int = 100,
    candidate_keys: Sequence[str] | None = None,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    connection = sqlite3.connect(database_path)
    try:
        query = """
            SELECT dblp_key, document_url
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND abstract IS NULL
              AND document_url LIKE '%proceedings.mlr.press/v%'
        """
        parameters: list[Any] = [venue, year]
        if candidate_keys is not None:
            if not candidate_keys:
                rows = []
            else:
                placeholders = ",".join("?" for _ in candidate_keys)
                query += f" AND dblp_key IN ({placeholders})"
                parameters.extend(candidate_keys)
                query += " ORDER BY dblp_key"
                rows = connection.execute(query, parameters).fetchall()
        else:
            query += " ORDER BY dblp_key"
            rows = connection.execute(query, parameters).fetchall()
    finally:
        connection.close()
    candidates = [
        (str(dblp_key), str(document_url))
        for dblp_key, document_url in rows
    ]
    found = 0
    fetched = 0
    errors: list[dict[str, str]] = []
    status_counts: Counter[str] = Counter()
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        records = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    fetch_proceedings_page_record,
                    url,
                    year=year,
                    source="PMLR",
                ): (dblp_key, url)
                for dblp_key, url in batch
            }
            for future in as_completed(futures):
                dblp_key, url = futures[future]
                try:
                    records.append(future.result())
                except OfficialSourceError as exc:
                    errors.append(
                        {
                            "dblp_key": dblp_key,
                            "url": url,
                            "error": str(exc),
                        }
                    )
        fetched += len(records)
        report = apply_official_records(
            database_path,
            venue=venue,
            year=year,
            source="pmlr_page",
            records=records,
            candidate_keys=[dblp_key for dblp_key, _ in batch],
        )
        found += report["found"]
        status_counts.update(report["status"])
        processed = min(start + len(batch), len(candidates))
        if progress is not None:
            progress(processed, len(candidates), found)
    return {
        "source": "pmlr_page",
        "venue": venue,
        "year": year,
        "official_records": fetched,
        "selected_missing": len(candidates),
        "found": found,
        "remaining": _count_missing(
            database_path,
            venue=venue,
            year=year,
        ),
        "status": dict(sorted(status_counts.items())),
        "fetch_errors": errors,
    }


def enrich_neurips_from_pages(
    database_path: Path,
    *,
    year: int,
    workers: int = 16,
    batch_size: int = 100,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    if workers < 1:
        raise OfficialSourceError("workers must be a positive integer")
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT dblp_key, document_url
            FROM papers
            WHERE venue = 'NeurIPS' AND year = ?
              AND abstract IS NULL
              AND is_in_scope = 1
              AND document_url IS NOT NULL
            ORDER BY dblp_key
            """,
            (year,),
        ).fetchall()
        candidates = [
            (str(dblp_key), str(document_url))
            for dblp_key, document_url in rows
            if _is_neurips_abstract_url(str(document_url))
        ]
    finally:
        connection.close()

    found = 0
    fetched = 0
    errors: list[dict[str, str]] = []
    status_counts: Counter[str] = Counter()
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        records = []
        batch_errors: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    fetch_neurips_page_record,
                    url,
                    year=year,
                ): (dblp_key, url)
                for dblp_key, url in batch
            }
            for future in as_completed(futures):
                dblp_key, url = futures[future]
                try:
                    records.append(future.result())
                except OfficialSourceError as exc:
                    batch_errors[dblp_key] = str(exc)
                    errors.append(
                        {
                            "dblp_key": dblp_key,
                            "url": url,
                            "error": str(exc),
                        }
                    )
        fetched += len(records)
        report = apply_official_records(
            database_path,
            venue="NeurIPS",
            year=year,
            source="neurips_proceedings",
            records=records,
            candidate_keys=[dblp_key for dblp_key, _ in batch],
        )
        found += report["found"]
        status_counts.update(report["status"])
        processed = min(start + len(batch), len(candidates))
        if progress is not None:
            progress(processed, len(candidates), found)

    connection = sqlite3.connect(database_path)
    try:
        remaining = connection.execute(
            """
            SELECT COUNT(*)
            FROM papers
            WHERE venue = 'NeurIPS' AND year = ?
              AND abstract IS NULL
            """,
            (year,),
        ).fetchone()[0]
    finally:
        connection.close()
    return {
        "source": "neurips_proceedings",
        "venue": "NeurIPS",
        "year": year,
        "official_records": fetched,
        "selected_missing": len(candidates),
        "found": found,
        "remaining": remaining,
        "status": dict(sorted(status_counts.items())),
        "fetch_errors": errors,
    }


def fetch_neurips_page_record(
    url: str,
    *,
    year: int,
) -> dict[str, Any]:
    return fetch_proceedings_page_record(
        url,
        year=year,
        source="NeurIPS proceedings",
    )


def fetch_proceedings_page_record(
    url: str,
    *,
    year: int,
    source: str,
) -> dict[str, Any]:
    source_url = _https_url(url)
    text = _request_text_with_retry(
        source_url,
        source=source,
    )
    parsed = parse_proceedings_page(text)
    title = parsed.get("title")
    abstract = parsed.get("abstract")
    if title and source.casefold().startswith("ndss"):
        title = re.sub(
            r"\s+-\s+NDSS Symposium\s*$",
            "",
            title,
            flags=re.IGNORECASE,
        )
    if not title or not abstract:
        raise OfficialSourceError(
            f"{source} page is missing title or abstract: {source_url}"
        )
    path_name = Path(urllib.parse.urlsplit(source_url).path).name
    source_id = re.sub(r"-Abstract.*$", "", path_name)
    return {
        "source_id": source_id or source_url,
        "title": title,
        "abstract": abstract,
        "year": year,
        "url": source_url,
        "pdf_url": parsed.get("pdf_url"),
        "doi": parsed.get("doi"),
        "track": parsed.get("track"),
    }


def enrich_direct_official_pages(
    database_path: Path,
    *,
    venue: str,
    year: int,
    source: str,
    hosts: set[str],
    workers: int = 16,
    batch_size: int = 100,
    candidate_keys: Sequence[str] | None = None,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    normalized_hosts = {host.casefold() for host in hosts}
    connection = sqlite3.connect(database_path)
    try:
        query = """
            SELECT dblp_key, document_url
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND abstract IS NULL AND document_url IS NOT NULL
        """
        parameters: list[Any] = [venue, year]
        if candidate_keys is not None:
            if not candidate_keys:
                rows = []
            else:
                placeholders = ",".join("?" for _ in candidate_keys)
                query += f" AND dblp_key IN ({placeholders})"
                parameters.extend(candidate_keys)
                query += " ORDER BY dblp_key"
                rows = connection.execute(query, parameters).fetchall()
        else:
            query += " ORDER BY dblp_key"
            rows = connection.execute(query, parameters).fetchall()
    finally:
        connection.close()
    candidates = [
        (str(dblp_key), str(document_url))
        for dblp_key, document_url in rows
        if urllib.parse.urlsplit(
            str(document_url)
        ).netloc.casefold() in normalized_hosts
    ]

    found = 0
    fetched = 0
    errors: list[dict[str, str]] = []
    status_counts: Counter[str] = Counter()
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        records = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    fetch_proceedings_page_record,
                    url,
                    year=year,
                    source=source,
                ): (dblp_key, url)
                for dblp_key, url in batch
            }
            for future in as_completed(futures):
                dblp_key, url = futures[future]
                try:
                    records.append(future.result())
                except OfficialSourceError as exc:
                    errors.append(
                        {
                            "dblp_key": dblp_key,
                            "url": url,
                            "error": str(exc),
                        }
                    )
        fetched += len(records)
        report = apply_official_records(
            database_path,
            venue=venue,
            year=year,
            source=source,
            records=records,
            candidate_keys=[dblp_key for dblp_key, _ in batch],
        )
        found += report["found"]
        status_counts.update(report["status"])
        processed = min(start + len(batch), len(candidates))
        if progress is not None:
            progress(processed, len(candidates), found)
    return {
        "source": source,
        "venue": venue,
        "year": year,
        "official_records": fetched,
        "selected_missing": len(candidates),
        "found": found,
        "remaining": _count_missing(
            database_path,
            venue=venue,
            year=year,
        ),
        "status": dict(sorted(status_counts.items())),
        "fetch_errors": errors,
    }


def enrich_iclr_from_index(
    database_path: Path,
    *,
    year: int,
    workers: int = 16,
    batch_size: int = 100,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    index_url = (
        f"https://proceedings.iclr.cc/paper_files/paper/{year}"
    )
    index_text = _request_text_with_retry(
        index_url,
        source="ICLR proceedings",
    )
    index_records = parse_abstract_link_records(
        index_text,
        base_url=index_url,
    )
    if not index_records:
        raise OfficialSourceError(
            f"ICLR proceedings index returned no abstract links for {year}"
        )

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            """
            SELECT dblp_key, title
            FROM papers
            WHERE venue = 'ICLR' AND year = ?
              AND is_in_scope = 1 AND abstract IS NULL
            ORDER BY dblp_key
            """,
            (year,),
        ).fetchall()
    finally:
        connection.close()
    candidates_by_title: dict[str, list[str]] = {}
    for row in rows:
        candidates_by_title.setdefault(
            normalize_title(row["title"]),
            [],
        ).append(row["dblp_key"])
    candidate_key_by_url = {}
    for url, title in index_records:
        matches = candidates_by_title.get(
            normalize_title(title),
            [],
        )
        if len(matches) == 1:
            candidate_key_by_url[url] = matches[0]
    if len(rows) <= 100:
        for row in rows:
            if row["dblp_key"] in candidate_key_by_url.values():
                continue
            scores = sorted(
                (
                    (
                        title_similarity(row["title"], title),
                        url,
                    )
                    for url, title in index_records
                ),
                reverse=True,
            )
            if (
                scores
                and scores[0][0] >= 0.98
                and (
                    len(scores) == 1
                    or scores[0][0] - scores[1][0] >= 0.01
                )
            ):
                candidate_key_by_url[scores[0][1]] = row["dblp_key"]
    page_urls = list(candidate_key_by_url)

    found = 0
    fetched = 0
    errors: list[dict[str, str]] = []
    status_counts: Counter[str] = Counter()
    matched_candidate_keys: set[str] = set()
    for start in range(0, len(page_urls), batch_size):
        batch_urls = page_urls[start : start + batch_size]
        records = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    fetch_proceedings_page_record,
                    url,
                    year=year,
                    source="ICLR proceedings",
                ): url
                for url in batch_urls
            }
            for future in as_completed(futures):
                url = futures[future]
                try:
                    records.append(future.result())
                except OfficialSourceError as exc:
                    errors.append(
                        {"url": url, "error": str(exc)}
                    )
        fetched += len(records)
        batch_keys = []
        for record in records:
            candidate_key = candidate_key_by_url.get(record["url"])
            if candidate_key is not None:
                batch_keys.append(candidate_key)
                matched_candidate_keys.add(candidate_key)
        report = apply_official_records(
            database_path,
            venue="ICLR",
            year=year,
            source="iclr_proceedings",
            records=records,
            candidate_keys=batch_keys,
        )
        found += report["found"]
        status_counts.update(report["status"])
        processed = min(start + len(batch_urls), len(page_urls))
        if progress is not None:
            progress(processed, len(page_urls), found)

    return {
        "source": "iclr_proceedings",
        "venue": "ICLR",
        "year": year,
        "official_records": fetched,
        "selected_missing": len(matched_candidate_keys),
        "found": found,
        "remaining": _count_missing(
            database_path,
            venue="ICLR",
            year=year,
        ),
        "status": dict(sorted(status_counts.items())),
        "index_url": index_url,
        "fetch_errors": errors,
    }


def enrich_iclr_from_openreview(
    database_path: Path,
    *,
    year: int,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    missing_rows = _missing_iclr_rows(database_path, year=year)
    if len(missing_rows) <= 100:
        targeted_queries = _openreview_target_queries(missing_rows)
        records = (
            fetch_openreview_iclr_records(
                year,
                queries=targeted_queries,
            )
            if missing_rows
            else []
        )
        report = apply_official_records(
            database_path,
            venue="ICLR",
            year=year,
            source="openreview",
            records=records,
            candidate_keys=[
                str(dblp_key)
                for dblp_key, _ in missing_rows
            ],
        )
        report["search_records"] = len(records)
        report["targeted_queries"] = len(targeted_queries)
        return report

    records = fetch_openreview_iclr_records(
        year,
        progress=(
            (
                lambda processed, total: progress(
                    processed,
                    total,
                    0,
                )
            )
            if progress is not None
            else None
        ),
    )
    report = apply_official_records(
        database_path,
        venue="ICLR",
        year=year,
        source="openreview",
        records=records,
    )
    missing_rows = _missing_iclr_rows(database_path, year=year)

    targeted_records: list[dict[str, Any]] = []
    if missing_rows:
        targeted_queries = _openreview_target_queries(missing_rows)
        targeted_records = fetch_openreview_iclr_records(
            year,
            queries=targeted_queries,
        )
        targeted_report = apply_official_records(
            database_path,
            venue="ICLR",
            year=year,
            source="openreview",
            records=targeted_records,
            candidate_keys=[
                str(dblp_key)
                for dblp_key, _ in missing_rows
            ],
        )
        report["official_records"] += targeted_report[
            "official_records"
        ]
        report["found"] += targeted_report["found"]
        report["remaining"] = targeted_report["remaining"]
        status = Counter(report["status"])
        status.update(targeted_report["status"])
        report["status"] = dict(sorted(status.items()))
    else:
        targeted_queries = ()
    report["search_records"] = len(records) + len(targeted_records)
    report["targeted_queries"] = len(targeted_queries)
    return report


def _missing_iclr_rows(
    database_path: Path,
    *,
    year: int,
) -> list[tuple[str, str]]:
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT dblp_key, title
            FROM papers
            WHERE venue = 'ICLR' AND year = ? AND is_in_scope = 1
              AND abstract IS NULL
            ORDER BY dblp_key
            """,
            (year,),
        ).fetchall()
    finally:
        connection.close()
    return [
        (str(dblp_key), str(title))
        for dblp_key, title in rows
    ]


def _openreview_target_queries(
    rows: list[tuple[str, str]],
) -> tuple[str, ...]:
    queries = []
    for _, title in rows:
        tokens = [
            token
            for token in normalize_title(title).split()
            if len(token) >= 4
        ]
        if not tokens:
            queries.append(title.strip().removesuffix("."))
            continue
        queries.append(max(tokens, key=lambda token: (len(token), token)))
    return tuple(dict.fromkeys(queries))


def fetch_openreview_iclr_records(
    year: int,
    *,
    queries: tuple[str, ...] = ("the", "of"),
    progress: Callable[[int, int], None] | None = None,
) -> list[dict[str, Any]]:
    endpoint = "https://api.openreview.net/notes/search"
    invitation = (
        f"ICLR.cc/{year}/Conference/-/Blind_Submission"
    )
    limit = 1000
    by_forum: dict[str, dict[str, Any]] = {}
    processed = 0
    for query in queries:
        offset = 0
        total = 0
        while True:
            parameters = {
                "query": query,
                "invitation": invitation,
                "source": "forum",
                "limit": str(limit),
                "offset": str(offset),
            }
            text = _request_text_with_retry(
                f"{endpoint}?{urllib.parse.urlencode(parameters)}",
                source="OpenReview search",
            )
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise OfficialSourceError(
                    "OpenReview search returned invalid JSON"
                ) from exc
            notes = (
                payload.get("notes")
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(notes, list):
                raise OfficialSourceError(
                    "OpenReview search response is missing notes"
                )
            total = int(payload.get("count") or len(notes))
            for note in notes:
                if not isinstance(note, dict):
                    continue
                content = note.get("content")
                if not isinstance(content, dict):
                    continue
                title = _openreview_content_value(
                    content.get("title")
                )
                abstract = _openreview_content_value(
                    content.get("abstract")
                )
                forum = str(
                    note.get("forum") or note.get("id") or ""
                )
                if not title or not abstract or not forum:
                    continue
                pdf_value = _openreview_content_value(
                    content.get("pdf")
                )
                record = {
                    "source_id": forum,
                    "title": title,
                    "abstract": abstract,
                    "year": year,
                    "url": (
                        f"https://openreview.net/forum?id={forum}"
                    ),
                    "pdf_url": (
                        urllib.parse.urljoin(
                            "https://openreview.net",
                            pdf_value,
                        )
                        if pdf_value
                        else None
                    ),
                    "track": _openreview_content_value(
                        content.get("venue")
                    ),
                    "_modified": int(
                        note.get("tmdate")
                        or note.get("tcdate")
                        or 0
                    ),
                }
                existing = by_forum.get(forum)
                if (
                    existing is None
                    or record["_modified"] > existing["_modified"]
                ):
                    by_forum[forum] = record
            offset += len(notes)
            if progress is not None:
                progress(processed + offset, processed + total)
            if not notes or offset >= total:
                processed += offset
                break
            time.sleep(1.5)
        time.sleep(1.5)
    records = []
    for record in by_forum.values():
        record.pop("_modified", None)
        records.append(record)
    return records


def _openreview_content_value(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("value")
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


class _ProceedingsPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, str] = {}
        self._capture: str | None = None
        self._capture_depth = 0
        self._buffer: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        attributes = dict(attrs)
        if tag.casefold() == "meta":
            name = str(
                attributes.get("name")
                or attributes.get("property")
                or ""
            ).casefold()
            content = str(attributes.get("content") or "").strip()
            metadata_names = {
                "citation_title": "title",
                "citation_doi": "doi",
                "citation_pdf_url": "pdf_url",
                "citation_abstract": "abstract",
                "dc.title": "title",
                "dc.description": "abstract",
                "og:title": "title",
            }
            target = metadata_names.get(name)
            if target and content:
                self.values[target] = content
        if self._capture is not None:
            self._capture_depth += 1
            return
        classes = set(str(attributes.get("class") or "").split())
        class_targets = {
            "paper-title": "title",
            "event-title": "title",
            "paper-abstract": "abstract",
            "paper-track": "track",
            "abstract": "abstract",
            "abstractInFull": "abstract",
            "field-name-field-paper-description": "abstract",
        }
        element_id = str(attributes.get("id") or "")
        id_targets = {
            "page-title": "title",
            "abstractText": "abstract",
        }
        target = id_targets.get(element_id)
        if target:
            self._capture = target
            self._capture_depth = 1
            self._buffer = []
            return
        for class_name, target in class_targets.items():
            if class_name in classes:
                self._capture = target
                self._capture_depth = 1
                self._buffer = []
                break

    def handle_endtag(self, tag: str) -> None:
        if self._capture is None:
            return
        self._capture_depth -= 1
        if self._capture_depth == 0:
            value = " ".join(" ".join(self._buffer).split())
            if value:
                self.values[self._capture] = value
            self._capture = None
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if tag.casefold() != "a":
            return
        href = dict(attrs).get("href")
        if href and "abstract" in href.casefold():
            self.hrefs.append(href)


class _AbstractLinkRecordParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.records: list[tuple[str, str]] = []
        self._href: str | None = None
        self._depth = 0
        self._buffer: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if self._href is not None:
            self._depth += 1
            return
        if tag.casefold() != "a":
            return
        href = dict(attrs).get("href")
        if href and "abstract" in href.casefold():
            self._href = href
            self._depth = 1
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if self._href is None:
            return
        self._depth -= 1
        if self._depth != 0:
            return
        title = " ".join(" ".join(self._buffer).split())
        if title:
            self.records.append((self._href, title))
        self._href = None
        self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._buffer.append(data)


def parse_abstract_links(text: str, *, base_url: str) -> list[str]:
    parser = _LinkParser()
    parser.feed(text)
    return list(
        dict.fromkeys(
            urllib.parse.urljoin(base_url, href)
            for href in parser.hrefs
        )
    )


def parse_abstract_link_records(
    text: str,
    *,
    base_url: str,
) -> list[tuple[str, str]]:
    parser = _AbstractLinkRecordParser()
    parser.feed(text)
    return list(
        dict.fromkeys(
            (
                urllib.parse.urljoin(base_url, href),
                title,
            )
            for href, title in parser.records
        )
    )


def parse_proceedings_page(text: str) -> dict[str, str]:
    parser = _ProceedingsPageParser()
    parser.feed(text)
    values = parser.values
    if not values.get("abstract"):
        paper_data = re.search(
            r'<div[^>]+class=["\'][^"\']*\bpaper-data\b[^"\']*'
            r'["\'][^>]*>(?P<content>.*?)</div>',
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if paper_data:
            content = re.sub(
                r"<p[^>]*>\s*<strong>.*?</strong>\s*</p>",
                "",
                paper_data.group("content"),
                count=1,
                flags=re.IGNORECASE | re.DOTALL,
            )
            values["abstract"] = _fragment_text(content)
    if not values.get("abstract"):
        match = re.search(
            r"<h[1-6][^>]*>\s*Abstract\s*</h[1-6]>\s*"
            r"<p[^>]*>(?P<abstract>.*?)</p>",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if match:
            values["abstract"] = _fragment_text(
                match.group("abstract")
            )
    if not values.get("pdf_url"):
        pdf_match = re.search(
            r'<a[^>]+class=["\'][^"\']*\bpdf-button\b[^"\']*'
            r'["\'][^>]+href=["\'](?P<url>[^"\']+)',
            text,
            flags=re.IGNORECASE,
        )
        if pdf_match:
            values["pdf_url"] = html.unescape(pdf_match.group("url"))
    return values


class _FragmentTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _fragment_text(value: str) -> str:
    parser = _FragmentTextParser()
    parser.feed(value)
    text = " ".join(" ".join(parser.parts).split())
    return re.sub(r"\s+([,.;:!?])", r"\1", text)


def _is_neurips_abstract_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.casefold()
    return (
        parsed.netloc.casefold() in NEURIPS_PAGE_HOSTS
        and (
            "abstract" in path
            or re.fullmatch(r"/virtual/\d{4}/poster/\d+/?", path)
            is not None
        )
    )


def _https_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.casefold() == "http":
        return urllib.parse.urlunsplit(
            ("https", parsed.netloc, parsed.path, parsed.query, parsed.fragment)
        )
    return url


def _request_text_with_retry(
    url: str,
    *,
    source: str,
    attempts: int = 5,
) -> str:
    last_error: OfficialSourceError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return _request_text(url, source=source, timeout=45)
        except OfficialSourceError as exc:
            last_error = exc
            message = str(exc)
            if "HTTP 404" in message or attempt == attempts:
                break
            delay = (
                min(2 ** attempt, 30)
                if "HTTP 429" in message
                else float(attempt)
            )
            time.sleep(delay)
    raise last_error or OfficialSourceError(f"{source} request failed")


def _discover_optional_pmlr_volumes(
    database_path: Path,
    *,
    venue: str,
    year: int,
) -> list[int]:
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT document_url
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND document_url LIKE '%proceedings.mlr.press/v%'
            """,
            (venue, year),
        ).fetchall()
    finally:
        connection.close()
    volumes = set()
    for (document_url,) in rows:
        match = PMLR_VOLUME_PATTERN.search(str(document_url or ""))
        if match:
            volumes.add(int(match.group("volume")))
    return sorted(volumes)


def _count_missing(
    database_path: Path,
    *,
    venue: str,
    year: int,
) -> int:
    connection = sqlite3.connect(database_path)
    try:
        return int(
            connection.execute(
                """
                SELECT COUNT(*)
                FROM papers
                WHERE venue = ? AND year = ? AND is_in_scope = 1
                  AND abstract IS NULL
                """,
                (venue, year),
            ).fetchone()[0]
        )
    finally:
        connection.close()


def parse_bibtex(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    position = 0
    while True:
        start = text.find("@", position)
        if start < 0:
            break
        brace = text.find("{", start + 1)
        if brace < 0:
            raise OfficialSourceError("unterminated BibTeX entry type")
        entry_type = text[start + 1 : brace].strip()
        end = _find_balanced_end(text, brace)
        content = text[brace + 1 : end]
        comma = _find_top_level_comma(content)
        if comma < 0:
            raise OfficialSourceError("BibTeX entry is missing its key")
        key = content[:comma].strip()
        fields = _parse_bibtex_fields(content[comma + 1 :])
        entries.append(
            {
                "type": entry_type,
                "key": key,
                "fields": fields,
            }
        )
        position = end + 1
    return entries


def _parse_bibtex_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    position = 0
    length = len(text)
    while position < length:
        while position < length and (
            text[position].isspace() or text[position] == ","
        ):
            position += 1
        if position >= length:
            break
        name_start = position
        while position < length and (
            text[position].isalnum() or text[position] in "_-"
        ):
            position += 1
        name = text[name_start:position].strip().casefold()
        while position < length and text[position].isspace():
            position += 1
        if not name or position >= length or text[position] != "=":
            raise OfficialSourceError("invalid BibTeX field assignment")
        position += 1
        while position < length and text[position].isspace():
            position += 1
        if position >= length:
            raise OfficialSourceError("missing BibTeX field value")

        if text[position] == "{":
            end = _find_balanced_end(text, position)
            value = text[position + 1 : end]
            position = end + 1
        elif text[position] == '"':
            position += 1
            value_start = position
            escaped = False
            while position < length:
                character = text[position]
                if character == '"' and not escaped:
                    break
                escaped = character == "\\" and not escaped
                if character != "\\":
                    escaped = False
                position += 1
            if position >= length:
                raise OfficialSourceError(
                    "unterminated quoted BibTeX value"
                )
            value = text[value_start:position]
            position += 1
        else:
            value_start = position
            while position < length and text[position] != ",":
                position += 1
            value = text[value_start:position].strip()
        fields[name] = value.strip()
    return fields


def _find_balanced_end(text: str, opening: int) -> int:
    depth = 0
    escaped = False
    for position in range(opening, len(text)):
        character = text[position]
        if character == "\\" and not escaped:
            escaped = True
            continue
        if not escaped:
            if character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth == 0:
                    return position
        escaped = False
    raise OfficialSourceError("unbalanced braces in BibTeX")


def _find_top_level_comma(text: str) -> int:
    depth = 0
    for position, character in enumerate(text):
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
        elif character == "," and depth == 0:
            return position
    return -1


def _clean_bibtex_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = html.unescape(value)
    cleaned = cleaned.replace("\\&", "&")
    cleaned = cleaned.replace("\\%", "%")
    cleaned = re.sub(r"[{}]", "", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned or None


def _parse_bibtex_authors(value: str | None) -> list[dict[str, Any]]:
    cleaned = _clean_bibtex_text(value)
    if not cleaned:
        return []
    authors = []
    for raw_name in re.split(r"\s+and\s+", cleaned):
        raw_name = " ".join(raw_name.split())
        if not raw_name:
            continue
        if "," in raw_name:
            family, given = raw_name.split(",", 1)
            name = " ".join(f"{given} {family}".split())
        else:
            name = raw_name
        if name:
            authors.append({"name": name, "affiliations": []})
    return authors


def _request_text(
    url: str,
    *,
    source: str,
    timeout: int = 120,
) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": (
                "text/html, application/xhtml+xml, text/plain, "
                "application/x-bibtex, */*"
            ),
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            content_encoding = str(
                response.headers.get("Content-Encoding") or ""
            ).casefold()
            if content_encoding == "gzip" or body.startswith(b"\x1f\x8b"):
                body = gzip.decompress(body)
            charset = response.headers.get_content_charset() or "utf-8"
            return body.decode(charset)
    except urllib.error.HTTPError as exc:
        raise OfficialSourceError(
            f"{source} request failed with HTTP {exc.code}"
        ) from exc
    except (
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        ConnectionError,
        http.client.HTTPException,
    ) as exc:
        raise OfficialSourceError(f"{source} request failed") from exc
