from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from openpaper.abstracts import (
    _request_json,
    load_env,
    normalize_doi,
    require_api_key,
    title_similarity,
)
from openpaper.activity import (
    affiliation_signature,
    ensure_activity_schema,
    mark_affiliation_change,
)
from openpaper.dblp import ensure_author_schema


OPENALEX_WORKS_ENDPOINT = "https://api.openalex.org/works"
_DBLP_SUFFIX_PATTERN = re.compile(r"\s+\d{4}$")
_NAME_TOKEN_PATTERN = re.compile(r"[^\w]+", re.UNICODE)


class AffiliationError(RuntimeError):
    """Raised when paper-level affiliations cannot be collected safely."""


def ensure_affiliation_schema(connection: sqlite3.Connection) -> None:
    ensure_author_schema(connection)
    existing_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(papers)")
    }
    additions = {
        "affiliation_status": (
            "TEXT NOT NULL DEFAULT 'pending'"
        ),
        "affiliation_source": "TEXT",
        "affiliation_fetched_at": "TEXT",
        "affiliation_error": "TEXT",
    }
    for column, definition in additions.items():
        if column not in existing_columns:
            connection.execute(
                f"ALTER TABLE papers ADD COLUMN {column} {definition}"
            )
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS institutions (
            institution_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            ror TEXT,
            country_code TEXT,
            institution_type TEXT,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS paper_author_affiliations (
            dblp_key TEXT NOT NULL,
            author_position INTEGER NOT NULL,
            affiliation_position INTEGER NOT NULL,
            institution_id TEXT,
            display_name TEXT NOT NULL,
            raw_affiliation TEXT,
            source TEXT NOT NULL,
            source_work_id TEXT,
            match_method TEXT NOT NULL,
            match_confidence REAL NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (
                dblp_key,
                author_position,
                affiliation_position
            ),
            FOREIGN KEY (dblp_key)
                REFERENCES papers(dblp_key),
            FOREIGN KEY (dblp_key, author_position)
                REFERENCES paper_authors(dblp_key, position),
            FOREIGN KEY (institution_id)
                REFERENCES institutions(institution_id)
        );

        CREATE INDEX IF NOT EXISTS idx_affiliations_paper
            ON paper_author_affiliations (dblp_key, author_position);
        CREATE INDEX IF NOT EXISTS idx_affiliations_institution
            ON paper_author_affiliations (institution_id);

        CREATE TABLE IF NOT EXISTS affiliation_attempts (
            dblp_key TEXT NOT NULL,
            source TEXT NOT NULL,
            status TEXT NOT NULL,
            source_work_id TEXT,
            authors_total INTEGER NOT NULL,
            authors_matched INTEGER NOT NULL,
            authors_with_affiliation INTEGER NOT NULL,
            affiliations_stored INTEGER NOT NULL,
            error TEXT,
            attempted_at TEXT NOT NULL,
            PRIMARY KEY (dblp_key, source),
            FOREIGN KEY (dblp_key)
                REFERENCES papers(dblp_key)
        );

        CREATE INDEX IF NOT EXISTS idx_affiliation_attempts_status
            ON affiliation_attempts (source, status);
        """
    )
    ensure_activity_schema(connection)


def fetch_openalex_affiliation_batch(
    dois: Sequence[str],
    api_key: str,
    *,
    endpoint: str = OPENALEX_WORKS_ENDPOINT,
) -> dict[str, dict[str, Any]]:
    if not 1 <= len(dois) <= 50:
        raise AffiliationError("OpenAlex batch size must be 1 to 50")
    normalized_dois = [
        normalized
        for doi in dois
        if (normalized := normalize_doi(doi)) is not None
    ]
    parameters = urllib.parse.urlencode(
        {
            "filter": f"doi:{'|'.join(normalized_dois)}",
            "per_page": "50",
            "select": (
                "id,doi,title,publication_year,authorships"
            ),
            "api_key": api_key,
        }
    )
    payload = _request_json(
        f"{endpoint}?{parameters}",
        source="OpenAlex affiliations",
        method="GET",
    )
    try:
        results = payload["results"]
    except (KeyError, TypeError) as exc:
        raise AffiliationError(
            "OpenAlex affiliation response is missing results"
        ) from exc
    if not isinstance(results, list):
        raise AffiliationError(
            "OpenAlex affiliation results must be an array"
        )
    records: dict[str, dict[str, Any]] = {}
    for result in results:
        if not isinstance(result, dict):
            continue
        doi = normalize_doi(result.get("doi"))
        if doi is not None:
            records[doi] = result
    return records


def enrich_affiliations(
    database_path: Path,
    *,
    from_year: int,
    to_year: int,
    venue: str | None = None,
    env_path: Path = Path(".env"),
    limit: int | None = None,
    workers: int = 4,
    refresh: bool = False,
    report_path: Path | None = None,
    progress: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    if from_year > to_year:
        raise AffiliationError(
            "from_year must be less than or equal to to_year"
        )
    if workers < 1 or workers > 16:
        raise AffiliationError("workers must be between 1 and 16")
    if limit is not None and limit < 1:
        raise AffiliationError("limit must be greater than zero")
    if not database_path.exists():
        raise AffiliationError(
            f"database does not exist: {database_path}"
        )

    load_env(env_path)
    api_key = require_api_key("OPENALEX_API_KEY")
    papers = _select_papers(
        database_path,
        from_year=from_year,
        to_year=to_year,
        venue=venue,
        limit=limit,
        refresh=refresh,
    )
    batches = list(_chunks(papers, 50))
    totals = {
        "selected": len(papers),
        "batches": len(batches),
        "processed": 0,
        "matched_works": 0,
        "found": 0,
        "partial": 0,
        "not_found": 0,
        "not_matched": 0,
        "error": 0,
        "authors_total": 0,
        "authors_matched": 0,
        "authors_with_affiliation": 0,
        "affiliations_stored": 0,
    }
    completed_batches = 0

    def fetch_batch(
        batch: Sequence[dict[str, Any]],
    ) -> tuple[Sequence[dict[str, Any]], dict[str, dict[str, Any]]]:
        records = fetch_openalex_affiliation_batch(
            [paper["doi"] for paper in batch],
            api_key,
        )
        return batch, records

    if batches:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(fetch_batch, batch): batch
                for batch in batches
            }
            for future in as_completed(futures):
                batch = futures[future]
                try:
                    _, records = future.result()
                    report = apply_openalex_affiliation_batch(
                        database_path,
                        batch,
                        records,
                    )
                except Exception as exc:
                    report = _record_batch_error(
                        database_path,
                        batch,
                        str(exc),
                    )
                for key in totals:
                    if key in report and isinstance(report[key], int):
                        totals[key] += report[key]
                completed_batches += 1
                if progress is not None:
                    progress(
                        completed_batches,
                        len(batches),
                        totals["affiliations_stored"],
                    )

    summary = {
        "source": "openalex",
        "scope": {
            "from_year": from_year,
            "to_year": to_year,
            "venue": venue,
            "refresh": refresh,
            "limit": limit,
        },
        "results": totals,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return summary


def apply_openalex_affiliation_batch(
    database_path: Path,
    papers: Sequence[dict[str, Any]],
    records_by_doi: dict[str, dict[str, Any]],
) -> dict[str, int]:
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    report = {
        "processed": 0,
        "matched_works": 0,
        "found": 0,
        "partial": 0,
        "not_found": 0,
        "not_matched": 0,
        "error": 0,
        "authors_total": 0,
        "authors_matched": 0,
        "authors_with_affiliation": 0,
        "affiliations_stored": 0,
    }
    try:
        with connection:
            ensure_affiliation_schema(connection)
            for paper in papers:
                outcome = _apply_openalex_paper(
                    connection,
                    paper,
                    records_by_doi.get(
                        normalize_doi(paper["doi"]) or ""
                    ),
                )
                for key, value in outcome.items():
                    report[key] += value
        return report
    finally:
        connection.close()


def normalize_person_name(value: str) -> str:
    value = _DBLP_SUFFIX_PATTERN.sub("", value.strip())
    value = unicodedata.normalize("NFKD", value)
    value = "".join(
        character
        for character in value
        if not unicodedata.combining(character)
    )
    value = _NAME_TOKEN_PATTERN.sub(" ", value.casefold())
    return " ".join(value.split())


def person_name_similarity(left: str, right: str) -> float:
    normalized_left = normalize_person_name(left)
    normalized_right = normalize_person_name(right)
    if not normalized_left or not normalized_right:
        return 0.0
    if normalized_left == normalized_right:
        return 1.0
    left_tokens = normalized_left.split()
    right_tokens = normalized_right.split()
    if (
        left_tokens[-1] == right_tokens[-1]
        and left_tokens[0][0] == right_tokens[0][0]
    ):
        left_initials = "".join(token[0] for token in left_tokens)
        right_initials = "".join(token[0] for token in right_tokens)
        if (
            left_initials == right_initials
            or len(left_tokens) == 2
            or len(right_tokens) == 2
        ):
            return 0.92
    return SequenceMatcher(
        None,
        normalized_left,
        normalized_right,
        autojunk=False,
    ).ratio()


def match_authors(
    dblp_authors: Sequence[dict[str, Any]],
    openalex_authorships: Sequence[dict[str, Any]],
) -> dict[int, tuple[int, float, str]]:
    """Map DBLP author positions to OpenAlex authorship indexes."""
    matches: dict[int, tuple[int, float, str]] = {}
    used_openalex: set[int] = set()

    exact_dblp: dict[str, list[int]] = {}
    exact_openalex: dict[str, list[int]] = {}
    for index, author in enumerate(dblp_authors):
        exact_dblp.setdefault(
            normalize_person_name(author["name"]),
            [],
        ).append(index)
    for index, authorship in enumerate(openalex_authorships):
        exact_openalex.setdefault(
            normalize_person_name(_authorship_name(authorship)),
            [],
        ).append(index)
    for name, dblp_indexes in exact_dblp.items():
        openalex_indexes = exact_openalex.get(name, [])
        if name and len(dblp_indexes) == len(openalex_indexes) == 1:
            dblp_index = dblp_indexes[0]
            openalex_index = openalex_indexes[0]
            matches[dblp_index] = (
                openalex_index,
                1.0,
                "exact_name",
            )
            used_openalex.add(openalex_index)

    for index, author in enumerate(dblp_authors):
        if index in matches or index >= len(openalex_authorships):
            continue
        if index in used_openalex:
            continue
        score = person_name_similarity(
            author["name"],
            _authorship_name(openalex_authorships[index]),
        )
        if score >= 0.8:
            matches[index] = (index, score, "name_and_position")
            used_openalex.add(index)

    candidates: list[tuple[float, int, int]] = []
    for dblp_index, author in enumerate(dblp_authors):
        if dblp_index in matches:
            continue
        for openalex_index, authorship in enumerate(openalex_authorships):
            if openalex_index in used_openalex:
                continue
            score = person_name_similarity(
                author["name"],
                _authorship_name(authorship),
            )
            if score >= 0.88:
                candidates.append(
                    (score, dblp_index, openalex_index)
                )
    for score, dblp_index, openalex_index in sorted(
        candidates,
        reverse=True,
    ):
        if dblp_index in matches or openalex_index in used_openalex:
            continue
        matches[dblp_index] = (
            openalex_index,
            score,
            "unique_name_similarity",
        )
        used_openalex.add(openalex_index)
    return matches


def _select_papers(
    database_path: Path,
    *,
    from_year: int,
    to_year: int,
    venue: str | None,
    limit: int | None,
    refresh: bool,
) -> list[dict[str, Any]]:
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_affiliation_schema(connection)
        clauses = [
            "is_in_scope = 1",
            "year BETWEEN ? AND ?",
            "doi IS NOT NULL",
            "authors_json IS NOT NULL",
        ]
        parameters: list[Any] = [from_year, to_year]
        if venue:
            clauses.append("UPPER(venue) = UPPER(?)")
            parameters.append(venue)
        if not refresh:
            clauses.append(
                "affiliation_status IN ('pending', 'error')"
            )
        query = f"""
            SELECT dblp_key, doi, title, year, venue, authors_json
            FROM papers
            WHERE {' AND '.join(clauses)}
            ORDER BY year DESC, venue, dblp_key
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


def _apply_openalex_paper(
    connection: sqlite3.Connection,
    paper: dict[str, Any],
    work: dict[str, Any] | None,
) -> dict[str, int]:
    now = datetime.now(timezone.utc).isoformat()
    outcome = {
        "processed": 1,
        "matched_works": 0,
        "found": 0,
        "partial": 0,
        "not_found": 0,
        "not_matched": 0,
        "error": 0,
        "authors_total": 0,
        "authors_matched": 0,
        "authors_with_affiliation": 0,
        "affiliations_stored": 0,
    }
    authors = _paper_authors(connection, paper)
    outcome["authors_total"] = len(authors)
    if work is None:
        return _finish_paper(
            connection,
            paper,
            outcome,
            status="not_matched",
            source_work_id=None,
            error="DOI was not found in OpenAlex",
            now=now,
        )
    source_title = work.get("title")
    source_year = work.get("publication_year")
    similarity = (
        title_similarity(paper["title"], source_title)
        if isinstance(source_title, str)
        else 0.0
    )
    if (
        similarity < 0.88
        or not isinstance(source_year, int)
        or abs(paper["year"] - source_year) > 1
    ):
        return _finish_paper(
            connection,
            paper,
            outcome,
            status="not_matched",
            source_work_id=work.get("id"),
            error=(
                "OpenAlex DOI record failed title/year validation "
                f"(title_similarity={similarity:.3f})"
            ),
            now=now,
        )

    outcome["matched_works"] = 1
    authorships = work.get("authorships")
    if not isinstance(authorships, list):
        authorships = []
    matches = match_authors(authors, authorships)
    outcome["authors_matched"] = len(matches)
    before_affiliations = affiliation_signature(
        connection,
        paper["dblp_key"],
    )
    connection.execute(
        "DELETE FROM paper_author_affiliations WHERE dblp_key = ?",
        (paper["dblp_key"],),
    )
    for dblp_index, (
        openalex_index,
        confidence,
        method,
    ) in sorted(matches.items()):
        affiliations = _authorship_affiliations(
            authorships[openalex_index]
        )
        if affiliations:
            outcome["authors_with_affiliation"] += 1
        for position, affiliation in enumerate(affiliations, start=1):
            institution = affiliation["institution"]
            if institution is not None:
                _upsert_institution(
                    connection,
                    institution,
                    now=now,
                )
            connection.execute(
                """
                INSERT INTO paper_author_affiliations (
                    dblp_key,
                    author_position,
                    affiliation_position,
                    institution_id,
                    display_name,
                    raw_affiliation,
                    source,
                    source_work_id,
                    match_method,
                    match_confidence,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paper["dblp_key"],
                    authors[dblp_index]["position"],
                    position,
                    (
                        institution.get("id")
                        if institution is not None
                        else None
                    ),
                    affiliation["display_name"],
                    affiliation["raw_affiliation"],
                    "openalex",
                    work.get("id"),
                    method,
                    confidence,
                    now,
                ),
            )
            outcome["affiliations_stored"] += 1

    mark_affiliation_change(
        connection,
        paper["dblp_key"],
        before_affiliations,
        now=now,
    )

    if outcome["authors_with_affiliation"] == len(authors) and authors:
        status = "found"
    elif outcome["authors_with_affiliation"] > 0:
        status = "partial"
    else:
        status = "not_found"
    return _finish_paper(
        connection,
        paper,
        outcome,
        status=status,
        source_work_id=work.get("id"),
        error=None,
        now=now,
    )


def _finish_paper(
    connection: sqlite3.Connection,
    paper: dict[str, Any],
    outcome: dict[str, int],
    *,
    status: str,
    source_work_id: str | None,
    error: str | None,
    now: str,
) -> dict[str, int]:
    outcome[status] += 1
    connection.execute(
        """
        UPDATE papers
        SET affiliation_status = ?,
            affiliation_source = 'openalex',
            affiliation_fetched_at = ?,
            affiliation_error = ?
        WHERE dblp_key = ?
        """,
        (status, now, error, paper["dblp_key"]),
    )
    connection.execute(
        """
        INSERT INTO affiliation_attempts (
            dblp_key,
            source,
            status,
            source_work_id,
            authors_total,
            authors_matched,
            authors_with_affiliation,
            affiliations_stored,
            error,
            attempted_at
        ) VALUES (?, 'openalex', ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (dblp_key, source) DO UPDATE SET
            status = excluded.status,
            source_work_id = excluded.source_work_id,
            authors_total = excluded.authors_total,
            authors_matched = excluded.authors_matched,
            authors_with_affiliation =
                excluded.authors_with_affiliation,
            affiliations_stored = excluded.affiliations_stored,
            error = excluded.error,
            attempted_at = excluded.attempted_at
        """,
        (
            paper["dblp_key"],
            status,
            source_work_id,
            outcome["authors_total"],
            outcome["authors_matched"],
            outcome["authors_with_affiliation"],
            outcome["affiliations_stored"],
            error,
            now,
        ),
    )
    return outcome


def _paper_authors(
    connection: sqlite3.Connection,
    paper: dict[str, Any],
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT position, name, dblp_pid, orcid
        FROM paper_authors
        WHERE dblp_key = ?
        ORDER BY position
        """,
        (paper["dblp_key"],),
    ).fetchall()
    if rows:
        return [dict(row) for row in rows]
    try:
        value = json.loads(paper.get("authors_json") or "[]")
    except json.JSONDecodeError:
        return []
    return [
        author
        for author in value
        if isinstance(author, dict)
        and isinstance(author.get("position"), int)
        and isinstance(author.get("name"), str)
    ]


def _authorship_name(authorship: dict[str, Any]) -> str:
    raw_name = authorship.get("raw_author_name")
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name
    author = authorship.get("author")
    if isinstance(author, dict):
        display_name = author.get("display_name")
        if isinstance(display_name, str):
            return display_name
    return ""


def _authorship_affiliations(
    authorship: dict[str, Any],
) -> list[dict[str, Any]]:
    raw_values = [
        value.strip()
        for value in (authorship.get("raw_affiliation_strings") or [])
        if isinstance(value, str) and value.strip()
    ]
    raw_affiliation = " | ".join(dict.fromkeys(raw_values)) or None
    affiliations: list[dict[str, Any]] = []
    seen: set[str] = set()
    institutions = authorship.get("institutions")
    if isinstance(institutions, list):
        for institution in institutions:
            if not isinstance(institution, dict):
                continue
            display_name = institution.get("display_name")
            if not isinstance(display_name, str) or not display_name.strip():
                continue
            identity = (
                institution.get("id")
                or normalize_person_name(display_name)
            )
            if identity in seen:
                continue
            seen.add(identity)
            affiliations.append(
                {
                    "institution": institution,
                    "display_name": display_name.strip(),
                    "raw_affiliation": raw_affiliation,
                }
            )
    if affiliations:
        return affiliations
    for raw_value in raw_values:
        identity = normalize_person_name(raw_value)
        if identity in seen:
            continue
        seen.add(identity)
        affiliations.append(
            {
                "institution": None,
                "display_name": raw_value,
                "raw_affiliation": raw_value,
            }
        )
    return affiliations


def _upsert_institution(
    connection: sqlite3.Connection,
    institution: dict[str, Any],
    *,
    now: str,
) -> None:
    institution_id = institution.get("id")
    display_name = institution.get("display_name")
    if not institution_id or not display_name:
        return
    connection.execute(
        """
        INSERT INTO institutions (
            institution_id,
            display_name,
            ror,
            country_code,
            institution_type,
            source,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, 'openalex', ?)
        ON CONFLICT (institution_id) DO UPDATE SET
            display_name = excluded.display_name,
            ror = COALESCE(excluded.ror, institutions.ror),
            country_code = COALESCE(
                excluded.country_code,
                institutions.country_code
            ),
            institution_type = COALESCE(
                excluded.institution_type,
                institutions.institution_type
            ),
            updated_at = excluded.updated_at
        """,
        (
            institution_id,
            display_name,
            institution.get("ror"),
            institution.get("country_code"),
            institution.get("type"),
            now,
        ),
    )


def _record_batch_error(
    database_path: Path,
    papers: Sequence[dict[str, Any]],
    message: str,
) -> dict[str, int]:
    connection = sqlite3.connect(database_path)
    now = datetime.now(timezone.utc).isoformat()
    try:
        with connection:
            ensure_affiliation_schema(connection)
            for paper in papers:
                connection.execute(
                    """
                    UPDATE papers
                    SET affiliation_status = 'error',
                        affiliation_source = 'openalex',
                        affiliation_fetched_at = ?,
                        affiliation_error = ?
                    WHERE dblp_key = ?
                    """,
                    (now, message, paper["dblp_key"]),
                )
                connection.execute(
                    """
                    INSERT INTO affiliation_attempts (
                        dblp_key,
                        source,
                        status,
                        source_work_id,
                        authors_total,
                        authors_matched,
                        authors_with_affiliation,
                        affiliations_stored,
                        error,
                        attempted_at
                    ) VALUES (
                        ?, 'openalex', 'error', NULL, 0, 0, 0, 0, ?, ?
                    )
                    ON CONFLICT (dblp_key, source) DO UPDATE SET
                        status = 'error',
                        error = excluded.error,
                        attempted_at = excluded.attempted_at
                    """,
                    (paper["dblp_key"], message, now),
                )
        return {
            "processed": len(papers),
            "matched_works": 0,
            "found": 0,
            "partial": 0,
            "not_found": 0,
            "not_matched": 0,
            "error": len(papers),
            "authors_total": 0,
            "authors_matched": 0,
            "authors_with_affiliation": 0,
            "affiliations_stored": 0,
        }
    finally:
        connection.close()


def _chunks(
    values: Sequence[dict[str, Any]],
    size: int,
) -> Iterable[Sequence[dict[str, Any]]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]
