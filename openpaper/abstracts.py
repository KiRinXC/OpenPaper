from __future__ import annotations

import html
import http.client
import json
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from openpaper.text import normalize_abstract_text
from openpaper.venues import canonicalize_venue_acronym


S2_BATCH_ENDPOINT = "https://api.semanticscholar.org/graph/v1/paper/batch"
S2_BULK_SEARCH_ENDPOINT = (
    "https://api.semanticscholar.org/graph/v1/paper/search/bulk"
)
OPENALEX_WORKS_ENDPOINT = "https://api.openalex.org/works"
USER_AGENT = "OpenPaper/0.1 (conference abstract collection)"
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
SUPPORTED_SOURCES = ("semantic_scholar", "openalex")
TITLE_TOKEN_PATTERN = re.compile(r"[^\w]+", flags=re.UNICODE)
LATEX_FORMAT_PATTERN = re.compile(
    r"\\(?:text|textit|textbf|texttt|textrm|mathrm|mathbf|mathbb|"
    r"operatorname|underline|emph)"
    r"\s*\{([^{}]*)\}",
    flags=re.IGNORECASE,
)
LATEX_SYMBOLS = {
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "delta": "δ",
    "epsilon": "ϵ",
    "varepsilon": "ε",
    "phi": "ϕ",
    "varphi": "φ",
    "chi": "χ",
    "ell": "ℓ",
    "infty": "∞",
    "lambda": "λ",
    "mu": "μ",
    "pi": "π",
    "sigma": "σ",
    "tau": "τ",
}
LATEX_UPPERCASE_SYMBOLS = {
    "Delta": "Δ",
    "Gamma": "Γ",
    "Lambda": "Λ",
    "Phi": "Φ",
    "Pi": "Π",
    "Sigma": "Σ",
}
S2_VENUE_FILTERS = {
    "NeurIPS": "NeurIPS",
    "ICML": "ICML",
    "ICLR": "ICLR",
    "AAAI": "AAAI",
    "S&P": "IEEE Symposium on Security and Privacy",
    "CCS": "CCS",
    "USENIX Security": "USENIX Security Symposium",
    "NDSS": "NDSS",
    "ISCA": "ISCA",
    "MICRO": "MICRO",
    "HPCA": "HPCA",
    "ASPLOS": "ASPLOS",
}


class AbstractError(RuntimeError):
    """Raised when abstract enrichment cannot proceed safely."""


def load_env(path: Path, *, override: bool = False) -> set[str]:
    if not path.exists():
        return set()

    loaded: set[str] = set()
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").lstrip()
        if "=" not in line:
            raise AbstractError(
                f"invalid .env entry at {path}:{line_number}"
            )
        name, value = line.split("=", 1)
        name = name.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise AbstractError(
                f"invalid environment variable name at {path}:{line_number}"
            )
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {'"', "'"}
        ):
            value = value[1:-1]
        if override or name not in os.environ:
            os.environ[name] = value
        loaded.add(name)
    return loaded


def require_api_key(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise AbstractError(
            f"{name} is not set; add it to .env or the process environment"
        )
    return value


def normalize_doi(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if normalized.casefold().startswith(prefix):
            normalized = normalized[len(prefix) :]
            break
    return normalized.casefold() or None


def normalize_title(value: str) -> str:
    normalized = html.unescape(value)
    normalized = re.sub(
        r"\\mathbb\s*\{R\}",
        "ℝ",
        normalized,
        flags=re.IGNORECASE,
    )
    normalized = re.sub(
        r"\\mathcal\s*\{([A-Za-z])\}",
        r"\1",
        normalized,
        flags=re.IGNORECASE,
    )
    while LATEX_FORMAT_PATTERN.search(normalized):
        normalized = LATEX_FORMAT_PATTERN.sub(r"\1", normalized)
    symbol_names = (
        list(LATEX_SYMBOLS)
        + list(LATEX_UPPERCASE_SYMBOLS)
    )
    normalized = re.sub(
        r"\\(" + "|".join(symbol_names) + r")(?=[^A-Za-z]|$)",
        lambda match: (
            LATEX_UPPERCASE_SYMBOLS.get(match.group(1))
            or LATEX_SYMBOLS[match.group(1).casefold()]
        ),
        normalized,
    )
    normalized = re.sub(r"\\[!,;:]\s*", "", normalized)
    normalized = normalized.translate(
        str.maketrans("", "", "${}^_")
    )
    normalized = unicodedata.normalize("NFKC", normalized)
    normalized = re.sub(
        r"(?<=[α-ωΑ-Ω])\s+(?=[A-Za-z0-9])",
        "",
        normalized,
    )
    normalized = TITLE_TOKEN_PATTERN.sub(" ", normalized.casefold())
    return " ".join(normalized.split())


def title_similarity(left: str, right: str) -> float:
    normalized_left = normalize_title(left)
    normalized_right = normalize_title(right)
    if not normalized_left or not normalized_right:
        return 0.0
    if normalized_left == normalized_right:
        return 1.0
    return SequenceMatcher(
        None,
        normalized_left,
        normalized_right,
        autojunk=False,
    ).ratio()


def reconstruct_abstract(
    inverted_index: dict[str, list[int]] | None,
) -> str | None:
    if not inverted_index:
        return None
    positions = [
        position
        for word_positions in inverted_index.values()
        for position in word_positions
    ]
    if not positions:
        return None
    if min(positions) < 0:
        raise AbstractError("OpenAlex abstract contains a negative position")

    words: list[str | None] = [None] * (max(positions) + 1)
    for word, word_positions in inverted_index.items():
        if not isinstance(word, str) or not isinstance(word_positions, list):
            raise AbstractError("invalid OpenAlex abstract inverted index")
        for position in word_positions:
            if not isinstance(position, int) or words[position] is not None:
                raise AbstractError(
                    "invalid or duplicate OpenAlex abstract position"
                )
            words[position] = word
    if any(word is None for word in words):
        raise AbstractError("OpenAlex abstract positions are not contiguous")
    return " ".join(word for word in words if word is not None).strip() or None


def ensure_abstract_schema(connection: sqlite3.Connection) -> None:
    existing_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(papers)")
    }
    if not existing_columns:
        raise AbstractError("database does not contain a papers table")

    additions = {
        "abstract_status": "TEXT NOT NULL DEFAULT 'pending'",
        "abstract_source_url": "TEXT",
        "source_paper_id": "TEXT",
        "match_method": "TEXT",
        "match_confidence": "REAL",
        "abstract_fetched_at": "TEXT",
        "last_error": "TEXT",
        "doi_source": "TEXT",
        "pdf_url": "TEXT",
        "track": "TEXT",
        "is_in_scope": "INTEGER NOT NULL DEFAULT 1",
        "scope_reason": (
            "TEXT NOT NULL DEFAULT 'main_proceedings'"
        ),
    }
    for name, declaration in additions.items():
        if name not in existing_columns:
            connection.execute(
                f"ALTER TABLE papers ADD COLUMN {name} {declaration}"
            )

    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS abstract_attempts (
            dblp_key TEXT NOT NULL,
            source TEXT NOT NULL,
            lookup_id TEXT,
            status TEXT NOT NULL,
            source_paper_id TEXT,
            source_url TEXT,
            source_title TEXT,
            title_similarity REAL,
            error TEXT,
            attempted_at TEXT NOT NULL,
            PRIMARY KEY (dblp_key, source),
            FOREIGN KEY (dblp_key) REFERENCES papers(dblp_key)
        );
        CREATE INDEX IF NOT EXISTS idx_abstract_attempts_status
            ON abstract_attempts (source, status);
        CREATE TABLE IF NOT EXISTS manual_abstract_reviews (
            dblp_key TEXT PRIMARY KEY,
            decision TEXT NOT NULL,
            candidate_source TEXT NOT NULL,
            source_paper_id TEXT,
            source_url TEXT,
            source_title TEXT,
            candidate_year INTEGER,
            candidate_doi TEXT,
            verification_url TEXT,
            doi_verified INTEGER NOT NULL,
            title_verified INTEGER NOT NULL,
            year_verified INTEGER NOT NULL,
            content_verified INTEGER NOT NULL,
            reviewer TEXT NOT NULL,
            notes TEXT,
            reviewed_at TEXT NOT NULL,
            FOREIGN KEY (dblp_key) REFERENCES papers(dblp_key)
        );
        CREATE INDEX IF NOT EXISTS idx_papers_abstract_status
            ON papers (abstract_status);
        """
    )
    connection.execute(
        """
        UPDATE papers
        SET abstract_status = 'found'
        WHERE abstract IS NOT NULL
          AND abstract_status != 'found'
        """
    )
    if "doi" in existing_columns:
        connection.execute(
            """
            UPDATE papers
            SET doi_source = 'dblp'
            WHERE doi IS NOT NULL AND doi_source IS NULL
            """
        )
    from openpaper.activity import ensure_activity_schema

    ensure_activity_schema(connection)


def approve_manual_abstract(
    database_path: Path,
    *,
    dblp_key: str,
    abstract: str,
    candidate_source: str,
    source_paper_id: str,
    source_url: str,
    source_title: str,
    candidate_year: int | None,
    candidate_doi: str,
    verification_url: str,
    reviewer: str,
    notes: str,
) -> bool:
    cleaned_abstract = normalize_abstract_text(abstract)
    if not cleaned_abstract:
        raise AbstractError("manual review abstract must not be empty")
    normalized_candidate_doi = normalize_doi(candidate_doi)
    if normalized_candidate_doi is None:
        raise AbstractError("manual review candidate DOI is required")

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_abstract_schema(connection)
        candidate = connection.execute(
            """
            SELECT dblp_key, title, doi, abstract
            FROM papers
            WHERE dblp_key = ? AND is_in_scope = 1
            """,
            (dblp_key,),
        ).fetchone()
        if candidate is None:
            raise AbstractError(
                f"manual review paper does not exist: {dblp_key}"
            )
        if candidate["abstract"] is not None:
            return False
        if normalize_doi(candidate["doi"]) != normalized_candidate_doi:
            raise AbstractError(
                f"manual review DOI mismatch for {dblp_key}"
            )

        reviewed_at = datetime.now(timezone.utc).isoformat()
        review_source = f"{candidate_source}_manual_review"
        similarity = title_similarity(
            candidate["title"],
            source_title,
        )
        with connection:
            connection.execute(
                """
                UPDATE papers
                SET abstract = ?,
                    abstract_source = ?,
                    abstract_status = 'found',
                    abstract_source_url = ?,
                    source_paper_id = ?,
                    match_method = 'manual_doi_review',
                    match_confidence = 1.0,
                    abstract_fetched_at = ?,
                    last_error = NULL
                WHERE dblp_key = ? AND abstract IS NULL
                """,
                (
                    cleaned_abstract,
                    review_source,
                    source_url,
                    source_paper_id,
                    reviewed_at,
                    dblp_key,
                ),
            )
            _record_attempt(
                connection,
                candidate=dict(candidate),
                source=review_source,
                status="found",
                lookup_id=normalized_candidate_doi,
                source_paper_id=source_paper_id,
                source_url=source_url,
                source_title=source_title,
                similarity=similarity,
            )
            connection.execute(
                """
                INSERT INTO manual_abstract_reviews (
                    dblp_key, decision, candidate_source,
                    source_paper_id, source_url, source_title,
                    candidate_year, candidate_doi, verification_url,
                    doi_verified, title_verified, year_verified,
                    content_verified, reviewer, notes, reviewed_at
                ) VALUES (
                    ?, 'approved', ?, ?, ?, ?, ?, ?, ?,
                    1, 1, 1, 1, ?, ?, ?
                )
                ON CONFLICT(dblp_key) DO UPDATE SET
                    decision = excluded.decision,
                    candidate_source = excluded.candidate_source,
                    source_paper_id = excluded.source_paper_id,
                    source_url = excluded.source_url,
                    source_title = excluded.source_title,
                    candidate_year = excluded.candidate_year,
                    candidate_doi = excluded.candidate_doi,
                    verification_url = excluded.verification_url,
                    doi_verified = excluded.doi_verified,
                    title_verified = excluded.title_verified,
                    year_verified = excluded.year_verified,
                    content_verified = excluded.content_verified,
                    reviewer = excluded.reviewer,
                    notes = excluded.notes,
                    reviewed_at = excluded.reviewed_at
                """,
                (
                    dblp_key,
                    candidate_source,
                    source_paper_id,
                    source_url,
                    source_title,
                    candidate_year,
                    normalized_candidate_doi,
                    verification_url,
                    reviewer,
                    notes,
                    reviewed_at,
                ),
            )
        return True
    finally:
        connection.close()


def fetch_semantic_scholar_batch(
    dois: Sequence[str],
    api_key: str,
    *,
    endpoint: str = S2_BATCH_ENDPOINT,
) -> list[dict[str, Any] | None]:
    if not 1 <= len(dois) <= 500:
        raise AbstractError("Semantic Scholar batch size must be 1 to 500")
    query = urllib.parse.urlencode(
        {
            "fields": (
                "title,year,abstract,externalIds,url,publicationDate"
            )
        }
    )
    body = json.dumps(
        {"ids": [f"DOI:{doi}" for doi in dois]},
        separators=(",", ":"),
    ).encode("utf-8")
    payload = _request_json(
        f"{endpoint}?{query}",
        source="Semantic Scholar",
        method="POST",
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
        },
    )
    if not isinstance(payload, list) or len(payload) != len(dois):
        raise AbstractError(
            "Semantic Scholar batch response length does not match request"
        )
    return payload


def fetch_openalex_batch(
    dois: Sequence[str],
    api_key: str,
    *,
    endpoint: str = OPENALEX_WORKS_ENDPOINT,
) -> dict[str, dict[str, Any]]:
    if not 1 <= len(dois) <= 100:
        raise AbstractError("OpenAlex batch size must be 1 to 100")
    query = urllib.parse.urlencode(
        {
            "filter": f"doi:{'|'.join(dois)}",
            "per_page": "100",
            "select": (
                "id,doi,title,publication_year,abstract_inverted_index"
            ),
            "api_key": api_key,
        }
    )
    payload = _request_json(
        f"{endpoint}?{query}",
        source="OpenAlex",
        method="GET",
    )
    try:
        results = payload["results"]
    except (KeyError, TypeError) as exc:
        raise AbstractError("OpenAlex response is missing results") from exc
    if not isinstance(results, list):
        raise AbstractError("OpenAlex results must be an array")

    by_doi: dict[str, dict[str, Any]] = {}
    for result in results:
        doi = normalize_doi(result.get("doi"))
        if doi is not None:
            by_doi[doi] = result
    return by_doi


def fetch_semantic_scholar_venue_records(
    *,
    venue_filter: str,
    year: int,
    api_key: str,
    endpoint: str = S2_BULK_SEARCH_ENDPOINT,
    progress: Callable[[int, int], None] | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    token: str | None = None
    page = 0
    while True:
        parameters = {
            "query": "*",
            "venue": venue_filter,
            "year": str(year),
            "fields": (
                "title,year,abstract,externalIds,url,venue,"
                "publicationDate,openAccessPdf"
            ),
        }
        if token is not None:
            parameters["token"] = token
        payload = _request_json(
            f"{endpoint}?{urllib.parse.urlencode(parameters)}",
            source="Semantic Scholar bulk search",
            method="GET",
            headers={"x-api-key": api_key},
            timeout=120,
            attempts=6,
        )
        if not isinstance(payload, dict):
            raise AbstractError(
                "Semantic Scholar bulk search returned invalid data"
            )
        page_records = payload.get("data")
        if not isinstance(page_records, list):
            raise AbstractError(
                "Semantic Scholar bulk search is missing data"
            )
        records.extend(
            record
            for record in page_records
            if isinstance(record, dict)
        )
        page += 1
        if progress is not None:
            progress(page, len(records))
        next_token = payload.get("token")
        if not next_token:
            break
        token = str(next_token)
        time.sleep(1.05)
    return records


def enrich_title_matched_abstracts(
    database_path: Path,
    *,
    venue: str,
    year: int,
    env_path: Path = Path(".env"),
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    canonical_venue = canonicalize_venue_acronym(
        venue,
        S2_VENUE_FILTERS,
    )
    if canonical_venue is None:
        raise AbstractError(
            f"no Semantic Scholar venue filter configured for {venue}"
        )
    venue = canonical_venue
    venue_filter = S2_VENUE_FILTERS[venue]
    load_env(env_path)
    api_key = require_api_key("S2_API_KEY")
    connection = sqlite3.connect(database_path)
    try:
        with connection:
            ensure_abstract_schema(connection)
        selected_missing = connection.execute(
            """
            SELECT COUNT(*)
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND abstract IS NULL
            """,
            (venue, year),
        ).fetchone()[0]
    finally:
        connection.close()
    if selected_missing == 0:
        return {
            "source": "semantic_scholar_title",
            "venue": venue,
            "year": year,
            "venue_filter": venue_filter,
            "search_records": 0,
            "selected_missing": 0,
            "found": 0,
            "remaining": 0,
            "status": {},
        }

    results = fetch_semantic_scholar_venue_records(
        venue_filter=venue_filter,
        year=year,
        api_key=api_key,
        progress=progress,
    )
    records = []
    for result in results:
        title = str(result.get("title") or "").strip()
        abstract = str(result.get("abstract") or "").strip()
        if not title or not abstract:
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
        source_id = str(result.get("paperId") or "")
        records.append(
            {
                "source_id": source_id,
                "title": title,
                "abstract": abstract,
                "year": result.get("year"),
                "url": (
                    str(result.get("url") or "")
                    or (
                        "https://www.semanticscholar.org/paper/"
                        f"{source_id}"
                    )
                ),
                "pdf_url": pdf_url,
                "doi": doi,
            }
        )
    report = apply_official_records(
        database_path,
        venue=venue,
        year=year,
        source="semantic_scholar_title",
        records=records,
    )
    report["venue_filter"] = venue_filter
    report["search_records"] = len(results)
    report["records_with_abstract"] = len(records)
    return report


def _request_json(
    url: str,
    *,
    source: str,
    method: str,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    attempts: int = 4,
    timeout: int = 60,
) -> Any:
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            **(headers or {}),
        },
        method=method,
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code not in RETRYABLE_HTTP_STATUS or attempt == attempts:
                raise AbstractError(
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
                raise AbstractError(
                    f"{source} request failed after {attempts} attempts"
                ) from exc
            delay = min(2 ** attempt, 30)
        time.sleep(delay)
    raise AbstractError(f"{source} request failed")


def _retry_delay(attempt: int, retry_after: str | None) -> int:
    if retry_after:
        try:
            return min(max(int(retry_after), 1), 60)
        except ValueError:
            pass
    return min(2 ** attempt, 30)


def _chunks(
    values: Sequence[dict[str, Any]],
    size: int,
) -> Iterable[Sequence[dict[str, Any]]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _candidate_match(
    candidate: dict[str, Any],
    *,
    source_title: str | None,
    source_year: int | None,
) -> tuple[str, float]:
    if not source_title:
        return "review", 0.0
    similarity = title_similarity(candidate["title"], source_title)
    year_difference = (
        abs(candidate["publication_year"] - source_year)
        if source_year is not None
        else 0
    )
    if similarity < 0.85 or year_difference > 1:
        return "review", similarity
    confidence = 1.0 if similarity == 1.0 and year_difference == 0 else 0.99
    return "accepted", confidence


def _record_attempt(
    connection: sqlite3.Connection,
    *,
    candidate: dict[str, Any],
    source: str,
    status: str,
    lookup_id: str,
    source_paper_id: str | None = None,
    source_url: str | None = None,
    source_title: str | None = None,
    similarity: float | None = None,
    error: str | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO abstract_attempts (
            dblp_key, source, lookup_id, status, source_paper_id,
            source_url, source_title, title_similarity, error, attempted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dblp_key, source) DO UPDATE SET
            lookup_id = excluded.lookup_id,
            status = excluded.status,
            source_paper_id = excluded.source_paper_id,
            source_url = excluded.source_url,
            source_title = excluded.source_title,
            title_similarity = excluded.title_similarity,
            error = excluded.error,
            attempted_at = excluded.attempted_at
        """,
        (
            candidate["dblp_key"],
            source,
            lookup_id,
            status,
            source_paper_id,
            source_url,
            source_title,
            similarity,
            error,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _save_abstract(
    connection: sqlite3.Connection,
    *,
    candidate: dict[str, Any],
    abstract: str,
    source: str,
    source_paper_id: str,
    source_url: str,
    confidence: float,
    match_method: str = "doi",
) -> bool:
    cleaned_abstract = normalize_abstract_text(abstract)
    if not cleaned_abstract:
        return False
    fetched_at = datetime.now(timezone.utc).isoformat()
    cursor = connection.execute(
        """
        UPDATE papers
        SET abstract = ?,
            abstract_source = ?,
            abstract_status = 'found',
            abstract_source_url = ?,
            source_paper_id = ?,
            match_method = ?,
            match_confidence = ?,
            abstract_fetched_at = ?,
            last_error = NULL
        WHERE dblp_key = ?
          AND abstract IS NULL
        """,
        (
            cleaned_abstract,
            source,
            source_url,
            source_paper_id,
            match_method,
            confidence,
            fetched_at,
            candidate["dblp_key"],
        ),
    )
    return cursor.rowcount == 1


def apply_official_records(
    database_path: Path,
    *,
    venue: str,
    year: int,
    source: str,
    records: Sequence[dict[str, Any]],
    candidate_keys: Sequence[str] | None = None,
    year_tolerance: int = 0,
    require_doi_compatibility: bool = True,
) -> dict[str, Any]:
    if year_tolerance < 0:
        raise AbstractError("year_tolerance must not be negative")
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_abstract_schema(connection)
        query = """
            SELECT dblp_key, title, venue, publication_year, doi,
                   document_url
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND abstract IS NULL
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
        candidates = [dict(row) for row in rows]
        records_by_title: dict[str, list[dict[str, Any]]] = {}
        records_by_url: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            title = str(record.get("title") or "").strip()
            abstract = str(record.get("abstract") or "").strip()
            if not title or not abstract:
                continue
            records_by_title.setdefault(
                normalize_title(title),
                [],
            ).append(record)
            source_url = _normalize_match_url(record.get("url"))
            if source_url:
                records_by_url.setdefault(source_url, []).append(record)

        status_counts: Counter[str] = Counter()
        found = 0
        with connection:
            for candidate in candidates:
                lookup_id = normalize_title(candidate["title"])
                matches = records_by_title.get(lookup_id, [])
                match_method = "title_venue_year"
                candidate_url = _normalize_match_url(
                    candidate.get("document_url")
                )
                url_matches = (
                    records_by_url.get(candidate_url, [])
                    if candidate_url
                    else []
                )
                if len(matches) != 1 and len(url_matches) == 1:
                    matches = url_matches
                    lookup_id = candidate_url
                    match_method = "official_url"
                if not matches:
                    fuzzy_matches = sorted(
                        (
                            (
                                title_similarity(
                                    candidate["title"],
                                    str(record.get("title") or ""),
                                ),
                                record,
                            )
                            for record in records
                        ),
                        key=lambda item: item[0],
                        reverse=True,
                    )
                    if (
                        fuzzy_matches
                        and fuzzy_matches[0][0] >= 0.98
                        and (
                            len(fuzzy_matches) == 1
                            or fuzzy_matches[0][0]
                            - fuzzy_matches[1][0]
                            >= 0.01
                        )
                    ):
                        matches = [fuzzy_matches[0][1]]
                        match_method = "fuzzy_title_venue_year"
                if not matches:
                    status = "not_found"
                    _record_attempt(
                        connection,
                        candidate=candidate,
                        source=source,
                        status=status,
                        lookup_id=lookup_id,
                    )
                    status_counts[status] += 1
                    continue
                if len(matches) > 1:
                    status = "review"
                    _record_attempt(
                        connection,
                        candidate=candidate,
                        source=source,
                        status=status,
                        lookup_id=lookup_id,
                        error="multiple official records have the same title",
                    )
                    status_counts[status] += 1
                    continue

                record = matches[0]
                source_title = str(record["title"])
                similarity = title_similarity(
                    candidate["title"],
                    source_title,
                )
                source_year = record.get("year")
                source_doi = normalize_doi(record.get("doi"))
                candidate_doi = normalize_doi(candidate.get("doi"))
                if (
                    source_year is not None
                    and abs(int(source_year) - year) > year_tolerance
                ):
                    status = "review"
                elif (
                    require_doi_compatibility
                    and
                    source_doi
                    and candidate_doi
                    and source_doi != candidate_doi
                ):
                    status = "review"
                elif (
                    match_method == "title_venue_year"
                    and similarity < 0.95
                ):
                    status = "review"
                else:
                    status = "found"
                source_id = str(record.get("source_id") or lookup_id)
                source_url = str(record.get("url") or "")
                _record_attempt(
                    connection,
                    candidate=candidate,
                    source=source,
                    status=status,
                    lookup_id=lookup_id,
                    source_paper_id=source_id,
                    source_url=source_url or None,
                    source_title=source_title,
                    similarity=similarity,
                )
                status_counts[status] += 1
                if status == "found":
                    saved = _save_abstract(
                        connection,
                        candidate=candidate,
                        abstract=" ".join(
                            str(record["abstract"]).split()
                        ),
                        source=source,
                        source_paper_id=source_id,
                        source_url=source_url,
                        confidence=1.0,
                        match_method=match_method,
                    )
                    if saved:
                        _save_official_metadata(
                            connection,
                            candidate=candidate,
                            record=record,
                            source=source,
                        )
                        found += 1

            connection.executemany(
                """
                UPDATE papers
                SET abstract_status = CASE
                    WHEN abstract IS NOT NULL THEN 'found'
                    WHEN EXISTS (
                        SELECT 1 FROM abstract_attempts a
                        WHERE a.dblp_key = papers.dblp_key
                          AND a.status = 'review'
                    ) THEN 'review'
                    ELSE 'not_found'
                END
                WHERE dblp_key = ?
                """,
                [(candidate["dblp_key"],) for candidate in candidates],
            )
        remaining = connection.execute(
            """
            SELECT COUNT(*)
            FROM papers
            WHERE venue = ? AND year = ? AND is_in_scope = 1
              AND abstract IS NULL
            """,
            (venue, year),
        ).fetchone()[0]
        return {
            "source": source,
            "venue": venue,
            "year": year,
            "official_records": len(records),
            "selected_missing": len(candidates),
            "found": found,
            "remaining": remaining,
            "status": dict(sorted(status_counts.items())),
        }
    finally:
        connection.close()


def _save_official_metadata(
    connection: sqlite3.Connection,
    *,
    candidate: dict[str, Any],
    record: dict[str, Any],
    source: str,
) -> None:
    source_doi = normalize_doi(record.get("doi"))
    pdf_url = str(record.get("pdf_url") or "").strip() or None
    track = str(record.get("track") or "").strip() or None
    connection.execute(
        """
        UPDATE papers
        SET doi = COALESCE(doi, ?),
            doi_source = CASE
                WHEN doi IS NULL AND ? IS NOT NULL THEN ?
                ELSE doi_source
            END,
            pdf_url = COALESCE(?, pdf_url),
            track = COALESCE(?, track)
        WHERE dblp_key = ?
        """,
        (
            source_doi,
            source_doi,
            source,
            pdf_url,
            track,
            candidate["dblp_key"],
        ),
    )


def _normalize_match_url(value: Any) -> str | None:
    url = str(value or "").strip()
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url)
    if not parsed.netloc:
        return url.rstrip("/")
    path = urllib.parse.unquote(parsed.path).rstrip("/")
    return f"{parsed.netloc.casefold()}{path}"


def _process_s2_batch(
    connection: sqlite3.Connection,
    candidates: Sequence[dict[str, Any]],
    api_key: str,
) -> int:
    results = fetch_semantic_scholar_batch(
        [candidate["doi"] for candidate in candidates],
        api_key,
    )
    found = 0
    for candidate, result in zip(candidates, results):
        if result is None:
            _record_attempt(
                connection,
                candidate=candidate,
                source="semantic_scholar",
                status="not_found",
                lookup_id=candidate["doi"],
            )
            continue

        source_title = result.get("title")
        source_year = result.get("year")
        match_status, confidence = _candidate_match(
            candidate,
            source_title=source_title,
            source_year=source_year,
        )
        external_ids = result.get("externalIds")
        returned_doi = normalize_doi(
            external_ids.get("DOI")
            if isinstance(external_ids, dict)
            else None
        )
        if returned_doi != candidate["doi"]:
            match_status = "review"
            confidence = 0.0
        source_id = str(result.get("paperId") or "")
        source_url = str(
            result.get("url")
            or (
                f"https://www.semanticscholar.org/paper/{source_id}"
                if source_id
                else ""
            )
        )
        abstract = result.get("abstract")
        status = (
            "review"
            if match_status == "review"
            else ("found" if abstract else "no_abstract")
        )
        _record_attempt(
            connection,
            candidate=candidate,
            source="semantic_scholar",
            status=status,
            lookup_id=candidate["doi"],
            source_paper_id=source_id or None,
            source_url=source_url or None,
            source_title=source_title,
            similarity=title_similarity(
                candidate["title"],
                source_title or "",
            ),
        )
        if status == "found" and _save_abstract(
            connection,
            candidate=candidate,
            abstract=" ".join(str(abstract).split()),
            source="semantic_scholar",
            source_paper_id=source_id,
            source_url=source_url,
            confidence=confidence,
        ):
            found += 1
    return found


def _process_openalex_batch(
    connection: sqlite3.Connection,
    candidates: Sequence[dict[str, Any]],
    api_key: str,
) -> int:
    results = fetch_openalex_batch(
        [candidate["doi"] for candidate in candidates],
        api_key,
    )
    found = 0
    for candidate in candidates:
        result = results.get(candidate["doi"])
        if result is None:
            _record_attempt(
                connection,
                candidate=candidate,
                source="openalex",
                status="not_found",
                lookup_id=candidate["doi"],
            )
            continue

        source_title = result.get("title")
        source_year = result.get("publication_year")
        match_status, confidence = _candidate_match(
            candidate,
            source_title=source_title,
            source_year=source_year,
        )
        source_id = str(result.get("id") or "")
        try:
            abstract = reconstruct_abstract(
                result.get("abstract_inverted_index")
            )
            reconstruction_error = None
        except AbstractError as exc:
            abstract = None
            reconstruction_error = str(exc)

        if reconstruction_error is not None:
            status = "error"
        elif match_status == "review":
            status = "review"
        else:
            status = "found" if abstract else "no_abstract"
        _record_attempt(
            connection,
            candidate=candidate,
            source="openalex",
            status=status,
            lookup_id=candidate["doi"],
            source_paper_id=source_id or None,
            source_url=source_id or None,
            source_title=source_title,
            similarity=title_similarity(
                candidate["title"],
                source_title or "",
            ),
            error=reconstruction_error,
        )
        if status == "found" and _save_abstract(
            connection,
            candidate=candidate,
            abstract=abstract or "",
            source="openalex",
            source_paper_id=source_id,
            source_url=source_id,
            confidence=confidence,
        ):
            found += 1
    return found


def enrich_abstracts(
    database_path: Path,
    *,
    year: int,
    venue: str | None = None,
    sources: Sequence[str] = SUPPORTED_SOURCES,
    env_path: Path = Path(".env"),
    limit: int | None = None,
    candidate_keys: Sequence[str] | None = None,
    report_path: Path | None = None,
    export_path: Path | None = None,
    progress: Callable[[str, int, int, int], None] | None = None,
) -> dict[str, Any]:
    unknown_sources = sorted(set(sources) - set(SUPPORTED_SOURCES))
    if unknown_sources:
        raise AbstractError(
            f"unsupported abstract sources: {', '.join(unknown_sources)}"
        )
    if not sources:
        raise AbstractError("at least one abstract source is required")
    if limit is not None and limit < 1:
        raise AbstractError("limit must be a positive integer")

    load_env(env_path)
    api_keys = {
        "semantic_scholar": (
            require_api_key("S2_API_KEY")
            if "semantic_scholar" in sources
            else None
        ),
        "openalex": (
            require_api_key("OPENALEX_API_KEY")
            if "openalex" in sources
            else None
        ),
    }

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            ensure_abstract_schema(connection)
        scope_filter = "year = ? AND is_in_scope = 1"
        scope_parameters: tuple[Any, ...] = (year,)
        if venue is not None:
            scope_filter += " AND venue = ?"
            scope_parameters += (venue,)
        scope_total = connection.execute(
            f"SELECT COUNT(*) FROM papers WHERE {scope_filter}",
            scope_parameters,
        ).fetchone()[0]
        before_found = connection.execute(
            f"""
            SELECT COUNT(*)
            FROM papers
            WHERE {scope_filter} AND abstract IS NOT NULL
            """,
            scope_parameters,
        ).fetchone()[0]
        eligible_total = connection.execute(
            f"""
            SELECT COUNT(*)
            FROM papers
            WHERE {scope_filter} AND doi IS NOT NULL
            """,
            scope_parameters,
        ).fetchone()[0]

        query = f"""
            SELECT dblp_key, title, venue, publication_year, doi
            FROM papers
            WHERE {scope_filter}
              AND doi IS NOT NULL
              AND abstract IS NULL
        """
        parameters: list[Any] = list(scope_parameters)
        if candidate_keys is not None:
            unique_keys = tuple(dict.fromkeys(candidate_keys))
            if not unique_keys:
                query += " AND 0"
            else:
                placeholders = ", ".join("?" for _ in unique_keys)
                query += f" AND dblp_key IN ({placeholders})"
                parameters.extend(unique_keys)
        query += " ORDER BY dblp_key"
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        rows = connection.execute(query, parameters).fetchall()
        candidates = [
            {
                **dict(row),
                "doi": normalize_doi(row["doi"]),
            }
            for row in rows
        ]
        selected_keys = [candidate["dblp_key"] for candidate in candidates]
        found_by_source: Counter[str] = Counter()

        for source in sources:
            remaining = [
                candidate
                for candidate in candidates
                if connection.execute(
                    "SELECT abstract IS NULL FROM papers WHERE dblp_key = ?",
                    (candidate["dblp_key"],),
                ).fetchone()[0]
            ]
            batch_size = 500 if source == "semantic_scholar" else 100
            batches = list(_chunks(remaining, batch_size))
            for batch_number, batch in enumerate(batches, start=1):
                try:
                    with connection:
                        if source == "semantic_scholar":
                            found = _process_s2_batch(
                                connection,
                                batch,
                                api_keys[source] or "",
                            )
                        else:
                            found = _process_openalex_batch(
                                connection,
                                batch,
                                api_keys[source] or "",
                            )
                    found_by_source[source] += found
                except AbstractError as exc:
                    with connection:
                        for candidate in batch:
                            _record_attempt(
                                connection,
                                candidate=candidate,
                                source=source,
                                status="error",
                                lookup_id=candidate["doi"],
                                error=str(exc),
                            )
                            connection.execute(
                                """
                                UPDATE papers
                                SET abstract_status = 'error',
                                    last_error = ?
                                WHERE dblp_key = ? AND abstract IS NULL
                                """,
                                (str(exc), candidate["dblp_key"]),
                            )
                    raise
                if progress is not None:
                    progress(source, batch_number, len(batches), found)
                if source == "semantic_scholar" and batch_number < len(batches):
                    time.sleep(1.05)

        if selected_keys:
            with connection:
                connection.executemany(
                    """
                    UPDATE papers
                    SET abstract_status = CASE
                        WHEN abstract IS NOT NULL THEN 'found'
                        WHEN EXISTS (
                            SELECT 1 FROM abstract_attempts a
                            WHERE a.dblp_key = papers.dblp_key
                              AND a.status = 'review'
                        ) THEN 'review'
                        WHEN EXISTS (
                            SELECT 1 FROM abstract_attempts a
                            WHERE a.dblp_key = papers.dblp_key
                              AND a.status = 'no_abstract'
                        ) THEN 'no_abstract'
                        WHEN EXISTS (
                            SELECT 1 FROM abstract_attempts a
                            WHERE a.dblp_key = papers.dblp_key
                              AND a.status = 'error'
                        ) THEN 'error'
                        ELSE 'not_found'
                    END
                    WHERE dblp_key = ?
                    """,
                    [(key,) for key in selected_keys],
                )

        after_found = connection.execute(
            f"""
            SELECT COUNT(*)
            FROM papers
            WHERE {scope_filter} AND abstract IS NOT NULL
            """,
            scope_parameters,
        ).fetchone()[0]
        report = build_enrichment_report(
            connection,
            year=year,
            venue=venue,
            scope_total=scope_total,
            eligible_total=eligible_total,
            before_found=before_found,
            after_found=after_found,
            selected=len(candidates),
            sources=sources,
            found_by_source=found_by_source,
        )
        if export_path is not None:
            export_scope_jsonl(connection, year, venue, export_path)
        if report_path is not None:
            _write_json(report_path, report)
        return report
    finally:
        connection.close()


def build_enrichment_report(
    connection: sqlite3.Connection,
    *,
    year: int,
    venue: str | None,
    scope_total: int,
    eligible_total: int,
    before_found: int,
    after_found: int,
    selected: int,
    sources: Sequence[str],
    found_by_source: Counter[str],
) -> dict[str, Any]:
    paper_scope = "year = ? AND is_in_scope = 1"
    paper_parameters: tuple[Any, ...] = (year,)
    attempt_scope = "p.year = ? AND p.is_in_scope = 1"
    attempt_parameters: tuple[Any, ...] = (year,)
    if venue is not None:
        paper_scope += " AND venue = ?"
        paper_parameters += (venue,)
        attempt_scope += " AND p.venue = ?"
        attempt_parameters += (venue,)

    by_venue = {}
    for row in connection.execute(
        f"""
        SELECT venue,
               COUNT(*) AS total,
               SUM(doi IS NOT NULL) AS with_doi,
               SUM(abstract IS NOT NULL) AS with_abstract
        FROM papers
        WHERE {paper_scope}
        GROUP BY venue
        ORDER BY venue
        """,
        paper_parameters,
    ):
        by_venue[row["venue"]] = {
            "total": row["total"],
            "with_doi": row["with_doi"],
            "with_abstract": row["with_abstract"],
            "abstract_coverage": round(
                row["with_abstract"] / row["total"],
                6,
            ),
        }

    attempts = {}
    for source in sources:
        attempts[source] = dict(
            connection.execute(
                f"""
                SELECT status, COUNT(*)
                FROM abstract_attempts a
                JOIN papers p ON p.dblp_key = a.dblp_key
                WHERE {attempt_scope} AND a.source = ?
                GROUP BY status
                ORDER BY status
                """,
                (*attempt_parameters, source),
            ).fetchall()
        )

    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "year": year,
        "venue": venue,
        "sources": list(sources),
        "scope": {
            "total_papers": scope_total,
            "papers_with_doi": eligible_total,
            "papers_without_doi": scope_total - eligible_total,
            "selected_unresolved_doi_papers": selected,
        },
        "abstracts": {
            "before": before_found,
            "after": after_found,
            "found_this_run": after_found - before_found,
            "coverage": round(after_found / scope_total, 6)
            if scope_total
            else 0,
        },
        "found_this_run_by_source": {
            source: found_by_source[source]
            for source in sources
        },
        "attempt_status_by_source": attempts,
        "records_by_venue": by_venue,
    }


def export_scope_jsonl(
    connection: sqlite3.Connection,
    year: int,
    venue: str | None,
    path: Path,
) -> None:
    columns = [
        row[1]
        for row in connection.execute("PRAGMA table_info(papers)")
    ]
    query = "SELECT * FROM papers WHERE year = ? AND is_in_scope = 1"
    parameters: tuple[Any, ...] = (year,)
    if venue is not None:
        query += " AND venue = ?"
        parameters += (venue,)
    query += " ORDER BY venue, dblp_key"
    rows = connection.execute(query, parameters)
    records = []
    for row in rows:
        record = dict(zip(columns, row))
        authors_json = record.pop("authors_json", None)
        if authors_json is not None:
            try:
                record["authors"] = json.loads(authors_json)
            except json.JSONDecodeError as exc:
                raise AbstractError(
                    f"invalid authors_json for {record['dblp_key']}"
                ) from exc
        else:
            record["authors"] = []
        records.append(record)
    serialized = "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        for record in records
    )
    _atomic_write_text(path, serialized)


def export_year_jsonl(
    connection: sqlite3.Connection,
    year: int,
    path: Path,
) -> None:
    """Export all venues for one year."""
    export_scope_jsonl(connection, year, None, path)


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
