from __future__ import annotations

import json
import math
import random
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from openpaper.activity import (
    ActivityError,
    ensure_activity_schema,
    local_day_utc_bounds,
)
from openpaper.favorites import ensure_favorite_schema
from openpaper.publications import ensure_publication_schema
from openpaper.text import normalize_abstract_text
from openpaper.catalog import DEFAULT_TYPES, TYPE_LABELS, resolve_paper_id


class SearchError(RuntimeError):
    """Raised when the local paper search index cannot be used."""


SEARCH_START_MARKER = "\u0001"
SEARCH_END_MARKER = "\u0002"
_SEARCH_TOKEN_PATTERN = re.compile(r"[\w]+(?:[-'][\w]+)*", re.UNICODE)
_DBLP_AUTHOR_SUFFIX_PATTERN = re.compile(r"\s+\d{4}$")
SEARCH_MODES = frozenset({"keyword", "author"})
SEARCH_SORTS = frozenset({"auto", "relevance", "year_desc", "year_asc", "updated"})


def _year_weight(
    year: int,
    *,
    minimum_year: int,
    maximum_year: int,
    bias: float,
) -> float:
    if minimum_year == maximum_year:
        return 1.0
    position = (year - minimum_year) / (maximum_year - minimum_year)
    return 4.0 ** (
        (2.0 * bias - 1.0) * (2.0 * position - 1.0)
    )


def _weighted_choice(
    items: Sequence[tuple[Any, float]],
    rng: Any,
) -> Any:
    eligible = [(item, weight) for item, weight in items if weight > 0]
    total = math.fsum(weight for _, weight in eligible)
    if not eligible or total <= 0:
        raise SearchError(
            "no positive recommendation weights are available"
        )
    target = rng.random() * total
    cumulative = 0.0
    for item, weight in eligible:
        cumulative += weight
        if target < cumulative:
            return item
    return eligible[-1][0]


def _persisted_preference_value(value: Any, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SearchError(f"invalid persisted {field}: must be a number")
    normalized = float(value)
    if not math.isfinite(normalized) or not 0.0 <= normalized <= 1.0:
        raise SearchError(
            f"invalid persisted {field}: must be between 0.0 and 1.0"
        )
    if not math.isclose(
        normalized * 10,
        round(normalized * 10),
        abs_tol=1e-9,
    ):
        raise SearchError(
            f"invalid persisted {field}: must use increments of 0.1"
        )
    return round(normalized, 1)


def ensure_search_schema(
    database_path: Path,
    *,
    rebuild: bool = False,
) -> dict[str, Any]:
    """Create and optionally rebuild the SQLite FTS5 search index."""
    if not database_path.exists():
        raise SearchError(f"database does not exist: {database_path}")

    connection = sqlite3.connect(database_path)
    try:
        fts_exists = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = 'papers_fts'
            """
        ).fetchone() is not None
        with connection:
            ensure_publication_schema(connection)
            ensure_activity_schema(connection)
            ensure_favorite_schema(connection)
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_papers_search_filters
                ON papers (is_in_scope, year, venue, title)
                """
            )
            paper_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(papers)")
            }
            facet_columns = [
                "is_in_scope",
                "year",
                "venue",
                "area",
            ]
            if "publication_type" in paper_columns:
                facet_columns.append("publication_type")
            facet_columns.append("venue_name")
            if "abstract_status" in paper_columns:
                facet_columns.append("abstract_status")
            _ensure_index_columns(
                connection,
                index_name="idx_papers_facets",
                table_name="papers",
                columns=facet_columns,
            )
            _ensure_index_columns(
                connection,
                index_name="idx_papers_random_candidates",
                table_name="papers",
                columns=[
                    "is_in_scope",
                    *(
                        ["abstract_status"]
                        if "abstract_status" in paper_columns
                        else []
                    ),
                    "year",
                    "venue",
                ],
            )
            author_table_exists = connection.execute(
                """
                SELECT 1
                FROM sqlite_master
                WHERE type = 'table' AND name = 'paper_authors'
                """
            ).fetchone() is not None
            if author_table_exists:
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS
                        idx_paper_authors_name_nocase
                    ON paper_authors (name COLLATE NOCASE)
                    """
                )
            connection.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
                    title,
                    author_names,
                    abstract,
                    content = 'papers',
                    content_rowid = 'rowid',
                    tokenize = 'unicode61 remove_diacritics 2'
                )
                """
            )
            connection.executescript(
                """
                CREATE TRIGGER IF NOT EXISTS papers_search_after_insert
                AFTER INSERT ON papers BEGIN
                    INSERT INTO papers_fts(
                        rowid, title, author_names, abstract
                    ) VALUES (
                        new.rowid, new.title, new.author_names, new.abstract
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS papers_search_after_delete
                AFTER DELETE ON papers BEGIN
                    INSERT INTO papers_fts(
                        papers_fts, rowid, title, author_names, abstract
                    ) VALUES (
                        'delete',
                        old.rowid,
                        old.title,
                        old.author_names,
                        old.abstract
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS papers_search_after_update
                AFTER UPDATE OF title, author_names, abstract ON papers BEGIN
                    INSERT INTO papers_fts(
                        papers_fts, rowid, title, author_names, abstract
                    ) VALUES (
                        'delete',
                        old.rowid,
                        old.title,
                        old.author_names,
                        old.abstract
                    );
                    INSERT INTO papers_fts(
                        rowid, title, author_names, abstract
                    ) VALUES (
                        new.rowid,
                        new.title,
                        new.author_names,
                        new.abstract
                    );
                END;
                """
            )
            if rebuild or not fts_exists:
                connection.execute(
                    "INSERT INTO papers_fts(papers_fts) VALUES ('rebuild')"
                )
        indexed = connection.execute(
            """
            SELECT COUNT(*)
            FROM papers
            WHERE is_in_scope = 1
            """
        ).fetchone()[0]
        return {
            "database": database_path.as_posix(),
            "indexed_papers": indexed,
            "rebuilt": rebuild or not fts_exists,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    except sqlite3.OperationalError as exc:
        if "fts5" in str(exc).lower():
            raise SearchError(
                "this Python SQLite build does not include FTS5"
            ) from exc
        raise
    finally:
        connection.close()


def get_search_facets(
    database_path: Path,
    *,
    now: datetime | None = None,
    content_type: str = "default",
) -> dict[str, Any]:
    connection = _open_read_only(database_path)
    connection.row_factory = sqlite3.Row
    try:
        today_start, today_end = local_day_utc_bounds(
            connection,
            now=now,
        )
        active_join, active_scope, active_parameters = (
            _active_scope_query_parts(connection)
        )
        index_hint = (
            "INDEXED BY idx_papers_facets"
            if _has_index(connection, "idx_papers_facets")
            else ""
        )
        publication_type = (
            "MAX(p.publication_type)"
            if _has_column(connection, "papers", "publication_type")
            else "'conference'"
        )
        abstract_count = (
            "SUM(p.abstract_status = 'found')"
            if _has_column(connection, "papers", "abstract_status")
            else "SUM(p.abstract IS NOT NULL)"
        )
        today_count = (
            "SUM(CASE WHEN julianday(p.content_updated_at) >= "
            "julianday(?) AND julianday(p.content_updated_at) < "
            "julianday(?) THEN 1 ELSE 0 END)"
        )
        rows = connection.execute(
            f"""
            SELECT p.year,
                   p.venue,
                   MAX(p.venue_name) AS venue_name,
                   MAX(p.area) AS area,
                   {publication_type} AS publication_type,
                   COUNT(*) AS paper_count,
                   {abstract_count} AS with_abstract,
                   {today_count} AS today_update_count
            FROM papers AS p {index_hint}
            {active_join}
            WHERE {_type_clause(content_type)}
              AND {active_scope}
            GROUP BY p.year, p.venue
            """,
            (today_start, today_end, *active_parameters),
        ).fetchall()

        years = sorted(
            {int(row["year"]) for row in rows},
            reverse=True,
        )
        venues_by_id: dict[str, dict[str, Any]] = {}
        total_papers = 0
        with_abstract = 0
        for row in rows:
            paper_count = int(row["paper_count"] or 0)
            abstract_total = int(row["with_abstract"] or 0)
            total_papers += paper_count
            with_abstract += abstract_total
            venue = venues_by_id.setdefault(
                row["venue"],
                {
                    "id": row["venue"],
                    "name": row["venue_name"],
                    "area": row["area"],
                    "publication_type": row["publication_type"],
                    "count": 0,
                    "today_update_count": 0,
                    "updated_today": False,
                },
            )
            venue["count"] += paper_count
            venue["today_update_count"] += int(
                row["today_update_count"] or 0
            )
            venue["updated_today"] = bool(
                venue["today_update_count"]
            )
        area_order = {
            "ai": 1,
            "security": 2,
            "architecture": 3,
        }
        venues = sorted(
            venues_by_id.values(),
            key=lambda venue: (
                area_order.get(venue["area"], 4),
                venue["id"].casefold(),
            ),
        )
        return {
            "years": years,
            "venues": venues,
            "total_papers": total_papers,
            "with_abstract": with_abstract,
            "min_year": min(years) if years else None,
            "max_year": max(years) if years else None,
        }
    except ActivityError as exc:
        raise SearchError(str(exc)) from exc
    finally:
        connection.close()


def search_papers(
    database_path: Path,
    *,
    query: str = "",
    mode: str = "keyword",
    year: int | None = None,
    venues: Iterable[str] = (),
    page: int = 1,
    page_size: int = 20,
    now: datetime | None = None,
    content_type: str = "default",
    year_basis: str = "catalog",
    sort: str = "auto",
) -> dict[str, Any]:
    if page < 1:
        raise SearchError("page must be greater than or equal to 1")
    if page_size < 1 or page_size > 50:
        raise SearchError("page_size must be between 1 and 50")
    normalized_mode = mode.strip().lower()
    if normalized_mode not in SEARCH_MODES:
        raise SearchError(
            "mode must be either 'keyword' or 'author'"
        )

    venue_values_list: list[str] = []
    seen_venues: set[str] = set()
    for venue in venues:
        cleaned_venue = venue.strip() if venue else ""
        venue_key = cleaned_venue.casefold()
        if cleaned_venue and venue_key not in seen_venues:
            seen_venues.add(venue_key)
            venue_values_list.append(cleaned_venue)
    venue_values = tuple(venue_values_list)
    normalized_query = " ".join(query.split())
    fts_query = (
        build_keyword_fts_query(normalized_query)
        if normalized_mode == "keyword"
        else ""
    )
    normalized_sort = sort.strip().lower()
    if normalized_sort not in SEARCH_SORTS:
        raise SearchError(
            "sort must be auto, relevance, year_desc, year_asc, or updated"
        )
    if normalized_sort == "auto":
        normalized_sort = "relevance" if fts_query else "year_desc"
    if normalized_sort == "relevance" and not fts_query:
        normalized_sort = "year_desc"
    order = {
        "relevance": "relevance, p.year DESC, p.title, p.paper_id",
        "year_desc": "p.year DESC, p.title, p.paper_id",
        "year_asc": "p.year ASC, p.title, p.paper_id",
        "updated": "julianday(p.content_updated_at) DESC, p.year DESC, p.title, p.paper_id",
    }[normalized_sort]
    offset = (page - 1) * page_size

    connection = _open_read_only(database_path)
    connection.row_factory = sqlite3.Row
    try:
        today_bounds = local_day_utc_bounds(connection, now=now)
        active_scope, active_parameters = _active_scope_filter(connection)
        filters, parameters = _build_filters(
            year,
            venue_values,
            active_scope=active_scope,
            active_parameters=active_parameters,
            content_type=content_type,
            year_basis=year_basis,
        )
        matched_authors: dict[str, list[dict[str, Any]]] = {}
        if normalized_mode == "author" and normalized_query:
            _require_author_schema(connection)
            author_filter, author_parameters = _build_author_filter(
                normalized_query
            )
            author_matches = f"""
                (
                    SELECT DISTINCT pa.dblp_key
                    FROM paper_authors AS pa
                    WHERE {author_filter}
                ) AS author_matches
            """
            total = connection.execute(
                f"""
                SELECT COUNT(*)
                FROM {author_matches}
                CROSS JOIN papers AS p
                  ON p.dblp_key = author_matches.dblp_key
                WHERE {filters}
                """,
                (*author_parameters, *parameters),
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT p.*,
                   (SELECT json_group_array(json_object('venue',venue,'year',event_year,'record_type',record_type))
                    FROM (SELECT DISTINCT venue,event_year,record_type FROM paper_presentations WHERE paper_id=p.paper_id ORDER BY event_year,venue)) AS presentations_json,
                       NULL AS relevance,
                       NULL AS title_snippet,
                       NULL AS abstract_snippet
                FROM {author_matches}
                CROSS JOIN papers AS p
                  ON p.dblp_key = author_matches.dblp_key
                WHERE {filters}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                (
                    *author_parameters,
                    *parameters,
                    page_size,
                    offset,
                ),
            ).fetchall()
            matched_authors = _load_matched_authors(
                connection,
                [row["dblp_key"] for row in rows],
                author_filter,
                author_parameters,
            )
        elif normalized_mode == "author":
            total = 0
            rows = []
        elif fts_query:
            _require_search_index(connection)
            total = connection.execute(
                f"""
                SELECT COUNT(*)
                FROM papers_fts
                CROSS JOIN papers AS p
                  ON p.rowid = papers_fts.rowid
                WHERE papers_fts MATCH ?
                  AND {filters}
                """,
                (fts_query, *parameters),
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT p.*,
                   (SELECT json_group_array(json_object('venue',venue,'year',event_year,'record_type',record_type))
                    FROM (SELECT DISTINCT venue,event_year,record_type FROM paper_presentations WHERE paper_id=p.paper_id ORDER BY event_year,venue)) AS presentations_json,
                       bm25(papers_fts, 8.0, 3.0, 1.0) AS relevance,
                       snippet(
                           papers_fts,
                           0,
                           ?,
                           ?,
                           ' … ',
                           18
                       ) AS title_snippet,
                       snippet(
                           papers_fts,
                           2,
                           ?,
                           ?,
                           ' … ',
                           38
                       ) AS abstract_snippet
                FROM papers_fts
                CROSS JOIN papers AS p
                  ON p.rowid = papers_fts.rowid
                WHERE papers_fts MATCH ?
                  AND {filters}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                (
                    SEARCH_START_MARKER,
                    SEARCH_END_MARKER,
                    SEARCH_START_MARKER,
                    SEARCH_END_MARKER,
                    fts_query,
                    *parameters,
                    page_size,
                    offset,
                ),
            ).fetchall()
        else:
            total = connection.execute(
                f"""
                SELECT COUNT(*)
                FROM papers AS p
                WHERE {filters}
                """,
                parameters,
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT p.*,
                   (SELECT json_group_array(json_object('venue',venue,'year',event_year,'record_type',record_type))
                    FROM (SELECT DISTINCT venue,event_year,record_type FROM paper_presentations WHERE paper_id=p.paper_id ORDER BY event_year,venue)) AS presentations_json,
                       NULL AS relevance,
                       NULL AS title_snippet,
                       NULL AS abstract_snippet
                FROM papers AS p
                WHERE {filters}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                (*parameters, page_size, offset),
            ).fetchall()
        affiliations = _load_affiliations(
            connection,
            [row["dblp_key"] for row in rows],
        )
        favorite_ids = _load_favorite_ids(
            connection,
            [_row_value(row, "paper_id", row["dblp_key"]) for row in rows],
        )
        favorite_folders = _load_favorite_folders(
            connection,
            [_row_value(row, "paper_id", row["dblp_key"]) for row in rows],
        )
    except (sqlite3.OperationalError, ActivityError) as exc:
        raise SearchError(f"search query failed: {exc}") from exc
    finally:
        connection.close()

    return {
        "query": query.strip(),
        "mode": normalized_mode,
        "sort": normalized_sort,
        "year": year,
        "venues": list(venue_values),
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": max(1, (total + page_size - 1) // page_size),
        "items": [
            _serialize_paper(
                row,
                affiliations.get(row["dblp_key"], ()),
                matched_authors.get(row["dblp_key"], ()),
                today_bounds=today_bounds,
                is_favorite=(
                    _row_value(row, "paper_id", row["dblp_key"])
                    in favorite_ids
                ),
                favorite_folder_id=favorite_folders.get(
                    _row_value(row, "paper_id", row["dblp_key"]),
                    (None, None),
                )[0],
                favorite_folder_name=favorite_folders.get(
                    _row_value(row, "paper_id", row["dblp_key"]),
                    (None, None),
                )[1],
            )
            for row in rows
        ],
    }


def get_random_paper(
    database_path: Path,
    *,
    rng: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    if rng is None:
        rng = random.SystemRandom()
    connection = _open_read_only(database_path)
    connection.row_factory = sqlite3.Row
    try:
        today_bounds = local_day_utc_bounds(connection, now=now)
        active_join, active_scope, active_parameters = (
            _active_scope_query_parts(connection)
        )
        index_hint = (
            "INDEXED BY idx_papers_random_candidates"
            if _has_index(
                connection,
                "idx_papers_random_candidates",
            )
            else ""
        )
        has_abstract_status = _has_column(
            connection,
            "papers",
            "abstract_status",
        )
        abstract_filter = (
            "p.abstract_status = 'found'"
            if has_abstract_status
            else (
                "p.abstract IS NOT NULL "
                "AND LENGTH(TRIM(p.abstract)) > 0"
            )
        )
        has_recommendation_weight = bool(active_join) and _has_column(
            connection,
            "source_settings",
            "recommendation_weight",
        )
        recommendation_weight = (
            "MAX(active_source.recommendation_weight)"
            if has_recommendation_weight
            else "1.0"
        )
        candidates = connection.execute(
            f"""
            SELECT p.venue,
                   p.year,
                   COUNT(*) AS candidate_count,
                   {recommendation_weight} AS recommendation_weight
            FROM papers AS p {index_hint}
            {active_join}
            WHERE {_type_clause('default')}
              AND {abstract_filter}
              AND {active_scope}
            GROUP BY p.venue, p.year
            ORDER BY p.venue, p.year
            """,
            active_parameters,
        ).fetchall()
        if not candidates:
            return None

        year_bias = 0.5
        if _has_column(
            connection,
            "system_settings",
            "recommendation_year_bias",
        ):
            preference = connection.execute(
                """
                SELECT recommendation_year_bias
                FROM system_settings
                WHERE settings_id = 1
                """
            ).fetchone()
            if preference is not None:
                year_bias = _persisted_preference_value(
                    preference[0],
                    field="recommendation_year_bias",
                )

        venue_years: dict[str, list[tuple[int, int]]] = {}
        venue_weights: dict[str, float] = {}
        for candidate in candidates:
            venue = str(candidate["venue"])
            venue_years.setdefault(venue, []).append(
                (
                    int(candidate["year"]),
                    int(candidate["candidate_count"]),
                )
            )
            venue_weights[venue] = _persisted_preference_value(
                candidate["recommendation_weight"],
                field="recommendation_weight",
            )
        venue_choices = [
            (venue, venue_weights[venue])
            for venue in sorted(venue_years)
            if venue_weights[venue] > 0
        ]
        if not venue_choices:
            return None
        selected_venue = _weighted_choice(venue_choices, rng)

        years = venue_years[selected_venue]
        minimum_year = min(year for year, _ in years)
        maximum_year = max(year for year, _ in years)
        selected_year = _weighted_choice(
            [
                (
                    year,
                    candidate_count
                    * _year_weight(
                        year,
                        minimum_year=minimum_year,
                        maximum_year=maximum_year,
                        bias=year_bias,
                    ),
                )
                for year, candidate_count in years
            ],
            rng,
        )
        candidate_count = next(
            count for year, count in years if year == selected_year
        )
        offset = rng.randrange(candidate_count)
        selected = connection.execute(
            f"""
            SELECT p.rowid
            FROM papers AS p {index_hint}
            {active_join}
            WHERE {_type_clause('default')}
              AND {abstract_filter}
              AND {active_scope}
              AND p.venue = ?
              AND p.year = ?
            ORDER BY p.rowid
            LIMIT 1 OFFSET ?
            """,
            (
                *active_parameters,
                selected_venue,
                selected_year,
                offset,
            ),
        ).fetchone()
        if selected is None:
            return None
        row = connection.execute(
            """
            SELECT p.*,
                   (SELECT json_group_array(json_object('venue',venue,'year',event_year,'record_type',record_type))
                    FROM (SELECT DISTINCT venue,event_year,record_type FROM paper_presentations WHERE paper_id=p.paper_id ORDER BY event_year,venue)) AS presentations_json,
                   NULL AS relevance,
                   NULL AS title_snippet,
                   NULL AS abstract_snippet
            FROM papers AS p
            WHERE p.rowid = ?
            """,
            (selected["rowid"],),
        ).fetchone()
        if row is None:
            return None
        affiliations = _load_affiliations(
            connection,
            [row["dblp_key"]],
        )
        favorite_ids = _load_favorite_ids(
            connection,
            [_row_value(row, "paper_id", row["dblp_key"])],
        )
        favorite_folders = _load_favorite_folders(
            connection,
            [_row_value(row, "paper_id", row["dblp_key"])],
        )
        return _serialize_paper(
            row,
            affiliations.get(row["dblp_key"], ()),
            today_bounds=today_bounds,
            is_favorite=(
                _row_value(row, "paper_id", row["dblp_key"])
                in favorite_ids
            ),
            favorite_folder_id=favorite_folders.get(
                _row_value(row, "paper_id", row["dblp_key"]),
                (None, None),
            )[0],
            favorite_folder_name=favorite_folders.get(
                _row_value(row, "paper_id", row["dblp_key"]),
                (None, None),
            )[1],
        )
    except ActivityError as exc:
        raise SearchError(str(exc)) from exc
    finally:
        connection.close()


def get_paper(
    database_path: Path,
    dblp_key: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    connection = _open_read_only(database_path)
    connection.row_factory = sqlite3.Row
    try:
        today_bounds = local_day_utc_bounds(connection, now=now)
        row = connection.execute(
            """
            SELECT p.*,
                   (SELECT json_group_array(json_object('venue',venue,'year',event_year,'record_type',record_type))
                    FROM (SELECT DISTINCT venue,event_year,record_type FROM paper_presentations WHERE paper_id=p.paper_id ORDER BY event_year,venue)) AS presentations_json,
                   NULL AS relevance,
                   NULL AS title_snippet,
                   NULL AS abstract_snippet
            FROM papers AS p
            WHERE p.paper_id = ? AND p.is_in_scope = 1 AND p.record_type IN ('research','position')
            """,
            (resolve_paper_id(connection, dblp_key),),
        ).fetchone()
        if row is None:
            return None
        dblp_key = row["dblp_key"]
        affiliations = _load_affiliations(connection, [dblp_key])
        favorite_ids = _load_favorite_ids(
            connection,
            [_row_value(row, "paper_id", row["dblp_key"])],
        )
        favorite_folders = _load_favorite_folders(
            connection,
            [_row_value(row, "paper_id", row["dblp_key"])],
        )
        return _serialize_paper(
            row,
            affiliations.get(dblp_key, ()),
            today_bounds=today_bounds,
            is_favorite=(
                _row_value(row, "paper_id", row["dblp_key"])
                in favorite_ids
            ),
            favorite_folder_id=favorite_folders.get(
                _row_value(row, "paper_id", row["dblp_key"]),
                (None, None),
            )[0],
            favorite_folder_name=favorite_folders.get(
                _row_value(row, "paper_id", row["dblp_key"]),
                (None, None),
            )[1],
        )
    except ActivityError as exc:
        raise SearchError(str(exc)) from exc
    finally:
        connection.close()


def build_fts_query(value: str) -> str:
    """Convert ordinary user text into a safe FTS5 AND-prefix query."""
    tokens = _SEARCH_TOKEN_PATTERN.findall(value.strip())
    return " AND ".join(
        f'"{token.replace(chr(34), chr(34) * 2)}"*'
        for token in tokens
    )


def build_keyword_fts_query(value: str) -> str:
    """Build a safe title-and-abstract-only FTS5 query."""
    token_query = build_fts_query(value)
    if not token_query:
        return ""
    return f"{{title abstract}} : ({token_query})"


def _build_filters(
    year: int | None,
    venues: tuple[str, ...],
    *,
    active_scope: str = "1 = 1",
    active_parameters: Sequence[Any] = (),
    content_type: str = "default",
    year_basis: str = "catalog",
) -> tuple[str, tuple[Any, ...]]:
    if year_basis not in {"catalog", "presentation"}:
        raise SearchError("year_basis must be catalog or presentation")
    clauses = [_type_clause(content_type), active_scope]
    parameters: list[Any] = list(active_parameters)
    if year is not None:
        clauses.append("p.year = ?" if year_basis == "catalog" else "EXISTS (SELECT 1 FROM paper_presentations pe WHERE pe.paper_id=p.paper_id AND pe.event_year=?)")
        parameters.append(year)
    if venues:
        placeholders = ", ".join("?" for _ in venues)
        clauses.append(
            f"p.venue COLLATE NOCASE IN ({placeholders})"
        )
        parameters.extend(venues)
    return " AND ".join(clauses), tuple(parameters)


def _type_clause(value: str) -> str:
    types = DEFAULT_TYPES if value in {"default", "all"} else (value,)
    if any(t not in DEFAULT_TYPES for t in types):
        raise SearchError("本库仅收录所选会议的正式论文")
    return "p.is_in_scope=1 AND p.record_type IN (" + ",".join("'"+t+"'" for t in types) + ")"


def _serialize_paper(
    row: sqlite3.Row,
    affiliation_rows: Iterable[sqlite3.Row] = (),
    matched_authors: Iterable[dict[str, Any]] = (),
    *,
    today_bounds: tuple[str, str] | None = None,
    is_favorite: bool = False,
    favorite_folder_id: str | None = None,
    favorite_folder_name: str | None = None,
) -> dict[str, Any]:
    authors: list[dict[str, Any]] = []
    raw_authors = row["authors_json"]
    if raw_authors:
        try:
            value = json.loads(raw_authors)
            if isinstance(value, list):
                authors = [
                    dict(author)
                    for author in value
                    if isinstance(author, dict)
                ]
        except json.JSONDecodeError:
            authors = []
    for index, author in enumerate(authors, start=1):
        author.setdefault("position", index)
        author["affiliations"] = []

    institutions: list[dict[str, Any]] = []
    institution_ordinals: dict[str, int] = {}
    affiliations_by_author: dict[int, list[dict[str, Any]]] = {}
    for affiliation in affiliation_rows:
        identity = (
            affiliation["institution_id"]
            or affiliation["display_name"].casefold()
        )
        ordinal = institution_ordinals.get(identity)
        if ordinal is None:
            ordinal = len(institutions) + 1
            institution_ordinals[identity] = ordinal
            institutions.append(
                {
                    "ordinal": ordinal,
                    "institution_id": affiliation["institution_id"],
                    "display_name": affiliation["display_name"],
                    "raw_affiliation": affiliation["raw_affiliation"],
                    "ror": affiliation["ror"],
                    "country_code": affiliation["country_code"],
                    "institution_type": affiliation["institution_type"],
                    "source": affiliation["source"],
                }
            )
        affiliations_by_author.setdefault(
            affiliation["author_position"],
            [],
        ).append(
            {
                "ordinal": ordinal,
                "institution_id": affiliation["institution_id"],
                "display_name": affiliation["display_name"],
                "raw_affiliation": affiliation["raw_affiliation"],
                "source": affiliation["source"],
                "match_confidence": affiliation["match_confidence"],
            }
        )
    for author in authors:
        position = author.get("position")
        if isinstance(position, int):
            author["affiliations"] = affiliations_by_author.get(
                position,
                [],
            )
    content_updated_at = _row_value(
        row,
        "content_updated_at",
        _row_value(row, "updated_at", None),
    )
    return {
        "dblp_key": row["dblp_key"],
        "paper_id": _row_value(row, "paper_id", row["dblp_key"]),
        "dblp_record_key": _row_value(
            row,
            "dblp_record_key",
            row["dblp_key"],
        ),
        "publication_status": _row_value(
            row,
            "publication_status",
            "published",
        ),
        "metadata_source": _row_value(
            row,
            "metadata_source",
            "dblp",
        ),
        "title": row["title"],
        "title_snippet": row["title_snippet"],
        "authors": authors,
        "matched_authors": list(matched_authors),
        "institutions": institutions,
        "author_names": row["author_names"] or "",
        "abstract": normalize_abstract_text(row["abstract"]),
        "abstract_snippet": normalize_abstract_text(
            row["abstract_snippet"]
        ),
        "abstract_status": row["abstract_status"],
        "venue": row["venue"],
        "venue_name": row["venue_name"],
        "area": row["area"],
        "publication_type": _row_value(
            row,
            "publication_type",
            "conference",
        ),
        "year": row["year"],
        "publication_year": _row_value(row, "bibliographic_year", None),
        "publication_venue": _row_value(row, "publication_venue", None),
        "record_type": _row_value(row, "record_type", "research"),
        "record_type_label": TYPE_LABELS.get(_row_value(row, "record_type", "research"), "类型待核验"),
        "presentations": json.loads(_row_value(row, "presentations_json", "[]") or "[]"),
        "doi": row["doi"],
        "dblp_url": row["dblp_url"] or None,
        "document_url": row["document_url"],
        "pdf_url": row["pdf_url"],
        "abstract_source": row["abstract_source"],
        "abstract_source_url": row["abstract_source_url"],
        "affiliation_status": _row_value(
            row,
            "affiliation_status",
            "pending",
        ),
        "affiliation_source": _row_value(
            row,
            "affiliation_source",
            None,
        ),
        "relevance": row["relevance"],
        "content_updated_at": content_updated_at,
        "updated_today": _timestamp_in_bounds(
            content_updated_at,
            today_bounds,
        ),
        "is_favorite": is_favorite,
        "favorite_folder_id": favorite_folder_id,
        "favorite_folder_name": favorite_folder_name,
    }


def get_favorite_papers(
    database_path: Path,
    *,
    page: int = 1,
    page_size: int = 20,
    folder_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if page < 1:
        raise SearchError("page must be greater than or equal to 1")
    if page_size < 1 or page_size > 50:
        raise SearchError("page_size must be between 1 and 50")
    connection = _open_read_only(database_path)
    connection.row_factory = sqlite3.Row
    try:
        today_bounds = local_day_utc_bounds(connection, now=now)
        table_exists = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'favorites'
            """
        ).fetchone()
        if table_exists is None:
            return {
                "page": page,
                "page_size": page_size,
                "total": 0,
                "total_pages": 1,
                "items": [],
            }
        normalized_folder = str(folder_id or "").strip() or None
        folder_clause = ""
        folder_parameters: tuple[str, ...] = ()
        if normalized_folder is not None:
            folder_clause = " AND f.folder_id = ?"
            folder_parameters = (normalized_folder,)
            if connection.execute(
                "SELECT 1 FROM favorite_folders WHERE folder_id = ?",
                (normalized_folder,),
            ).fetchone() is None:
                raise SearchError("favorite folder not found")
        total = int(
            connection.execute(
                f"""
                SELECT COUNT(*)
                FROM favorites AS f
                JOIN papers AS p ON p.paper_id = f.paper_id
                WHERE p.is_in_scope=1 AND p.record_type IN ('research','position'){folder_clause}
                """,
                folder_parameters,
            ).fetchone()[0]
        )
        rows = connection.execute(
            f"""
            SELECT p.*,
                   (SELECT json_group_array(json_object('venue',venue,'year',event_year,'record_type',record_type))
                    FROM (SELECT DISTINCT venue,event_year,record_type FROM paper_presentations WHERE paper_id=p.paper_id ORDER BY event_year,venue)) AS presentations_json,
                   NULL AS relevance,
                   NULL AS title_snippet,
                   NULL AS abstract_snippet,
                   f.folder_id AS favorite_folder_id,
                   ff.name AS favorite_folder_name
            FROM favorites AS f
            JOIN papers AS p ON p.paper_id = f.paper_id
            JOIN favorite_folders AS ff ON ff.folder_id = f.folder_id
            WHERE p.is_in_scope=1 AND p.record_type IN ('research','position'){folder_clause}
            ORDER BY f.created_at DESC, f.paper_id
            LIMIT ? OFFSET ?
            """,
            (*folder_parameters, page_size, (page - 1) * page_size),
        ).fetchall()
        affiliations = _load_affiliations(
            connection,
            [row["dblp_key"] for row in rows],
        )
        return {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
            "items": [
                _serialize_paper(
                    row,
                    affiliations.get(row["dblp_key"], ()),
                    today_bounds=today_bounds,
                    is_favorite=True,
                    favorite_folder_id=row["favorite_folder_id"],
                    favorite_folder_name=row["favorite_folder_name"],
                )
                for row in rows
            ],
        }
    except ActivityError as exc:
        raise SearchError(str(exc)) from exc
    finally:
        connection.close()


def _load_favorite_ids(
    connection: sqlite3.Connection,
    paper_ids: Sequence[str],
) -> set[str]:
    normalized = tuple(dict.fromkeys(str(value) for value in paper_ids))
    if not normalized:
        return set()
    table_exists = connection.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'favorites'
        """
    ).fetchone()
    if table_exists is None:
        return set()
    placeholders = ", ".join("?" for _ in normalized)
    return {
        str(row[0])
        for row in connection.execute(
            f"SELECT paper_id FROM favorites "
            f"WHERE paper_id IN ({placeholders})",
            normalized,
        )
    }


def _load_favorite_folders(
    connection: sqlite3.Connection,
    paper_ids: Sequence[str],
) -> dict[str, tuple[str, str]]:
    normalized = tuple(dict.fromkeys(str(value) for value in paper_ids))
    if not normalized:
        return {}
    table_exists = connection.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'favorites'
        """
    ).fetchone()
    if table_exists is None:
        return {}
    placeholders = ", ".join("?" for _ in normalized)
    return {
        str(row[0]): (str(row[1]), str(row[2]))
        for row in connection.execute(
            f"""
            SELECT f.paper_id, f.folder_id, ff.name
            FROM favorites AS f
            JOIN favorite_folders AS ff ON ff.folder_id = f.folder_id
            WHERE f.paper_id IN ({placeholders})
            """,
            normalized,
        )
    }


def _timestamp_in_bounds(
    value: Any,
    bounds: tuple[str, str] | None,
) -> bool:
    if not value or bounds is None:
        return False
    try:
        timestamp = _parse_timestamp(str(value))
        start = _parse_timestamp(bounds[0])
        end = _parse_timestamp(bounds[1])
    except ValueError:
        return False
    return start <= timestamp < end


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _load_affiliations(
    connection: sqlite3.Connection,
    dblp_keys: Sequence[str],
) -> dict[str, list[sqlite3.Row]]:
    if not dblp_keys:
        return {}
    exists = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table'
          AND name = 'paper_author_affiliations'
        """
    ).fetchone()
    if exists is None:
        return {}
    placeholders = ", ".join("?" for _ in dblp_keys)
    rows = connection.execute(
        f"""
        SELECT paa.dblp_key,
               paa.author_position,
               paa.affiliation_position,
               paa.institution_id,
               paa.display_name,
               paa.raw_affiliation,
               paa.source,
               paa.match_confidence,
               i.ror,
               i.country_code,
               i.institution_type
        FROM paper_author_affiliations AS paa
        LEFT JOIN institutions AS i
          ON i.institution_id = paa.institution_id
        WHERE paa.dblp_key IN ({placeholders})
        ORDER BY
            paa.dblp_key,
            paa.author_position,
            paa.affiliation_position
        """,
        tuple(dblp_keys),
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(row["dblp_key"], []).append(row)
    return grouped


def _build_author_filter(query: str) -> tuple[str, tuple[str, ...]]:
    normalized_query = " ".join(query.split()).casefold()
    if _DBLP_AUTHOR_SUFFIX_PATTERN.search(normalized_query):
        return "pa.name = ? COLLATE NOCASE", (normalized_query,)
    return (
        """
        (
            pa.name = ? COLLATE NOCASE
            OR (
                pa.name >= ? COLLATE NOCASE
                AND pa.name <= ? COLLATE NOCASE
                AND SUBSTR(TRIM(pa.name), -5, 1) = ' '
                AND SUBSTR(TRIM(pa.name), -4)
                    GLOB '[0-9][0-9][0-9][0-9]'
            )
        )
        """,
        (
            normalized_query,
            f"{normalized_query} 0000",
            f"{normalized_query} 9999",
        ),
    )


def _load_matched_authors(
    connection: sqlite3.Connection,
    dblp_keys: Sequence[str],
    author_filter: str,
    author_parameters: Sequence[str],
) -> dict[str, list[dict[str, Any]]]:
    if not dblp_keys:
        return {}
    placeholders = ", ".join("?" for _ in dblp_keys)
    rows = connection.execute(
        f"""
        SELECT pa.dblp_key,
               pa.position,
               pa.dblp_pid,
               pa.name
        FROM paper_authors AS pa
        WHERE pa.dblp_key IN ({placeholders})
          AND {author_filter}
        ORDER BY pa.dblp_key, pa.position
        """,
        (*dblp_keys, *author_parameters),
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["dblp_key"], []).append(
            {
                "position": row["position"],
                "dblp_pid": row["dblp_pid"],
                "name": row["name"],
            }
        )
    return grouped


def _row_value(
    row: sqlite3.Row,
    key: str,
    default: Any,
) -> Any:
    return row[key] if key in row.keys() else default


def _open_read_only(database_path: Path) -> sqlite3.Connection:
    if not database_path.exists():
        raise SearchError(f"database does not exist: {database_path}")
    resolved = database_path.resolve()
    try:
        return sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    except sqlite3.OperationalError as exc:
        raise SearchError(f"cannot open database: {database_path}") from exc


def _active_scope_filter(
    connection: sqlite3.Connection,
) -> tuple[str, tuple[Any, ...]]:
    tables = {
        row[0]
        for row in connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name IN ('system_settings', 'source_settings')
            """
        )
    }
    if tables != {"system_settings", "source_settings"}:
        return "1 = 1", ()
    row = connection.execute(
        """
        SELECT data_start_year,
               CASE data_end_mode
                   WHEN 'current' THEN CAST(strftime('%Y', 'now') AS INTEGER)
                   ELSE data_end_year
               END AS effective_end_year
        FROM system_settings
        WHERE settings_id = 1
        """
    ).fetchone()
    if row is None:
        return "1 = 1", ()
    return (
        """
        p.year BETWEEN ? AND ?
        AND EXISTS (
            SELECT 1
            FROM source_settings AS active_source
            WHERE active_source.source_id = p.venue
              AND active_source.enabled = 1
        )
        """,
        (int(row[0]), int(row[1])),
    )


def _active_scope_query_parts(
    connection: sqlite3.Connection,
) -> tuple[str, str, tuple[Any, ...]]:
    tables = {
        row[0]
        for row in connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name IN ('system_settings', 'source_settings')
            """
        )
    }
    if tables != {"system_settings", "source_settings"}:
        return "", "1 = 1", ()
    row = connection.execute(
        """
        SELECT data_start_year,
               CASE data_end_mode
                   WHEN 'current' THEN CAST(strftime('%Y', 'now') AS INTEGER)
                   ELSE data_end_year
               END AS effective_end_year
        FROM system_settings
        WHERE settings_id = 1
        """
    ).fetchone()
    if row is None:
        return "", "1 = 1", ()
    return (
        """
        JOIN source_settings AS active_source
          ON active_source.source_id = p.venue
         AND active_source.enabled = 1
        """,
        "p.year BETWEEN ? AND ?",
        (int(row[0]), int(row[1])),
    )


def _has_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
) -> bool:
    return any(
        row[1] == column
        for row in connection.execute(f"PRAGMA table_info({table})")
    )


def _has_index(
    connection: sqlite3.Connection,
    index_name: str,
) -> bool:
    return connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'index' AND name = ?
        """,
        (index_name,),
    ).fetchone() is not None


def _ensure_index_columns(
    connection: sqlite3.Connection,
    *,
    index_name: str,
    table_name: str,
    columns: Sequence[str],
) -> None:
    existing_columns = [
        row[2]
        for row in connection.execute(
            f"PRAGMA index_info({index_name})"
        )
    ]
    if existing_columns == list(columns):
        return
    connection.execute(f"DROP INDEX IF EXISTS {index_name}")
    connection.execute(
        f"""
        CREATE INDEX {index_name}
        ON {table_name} ({", ".join(columns)})
        """
    )


def _require_search_index(connection: sqlite3.Connection) -> None:
    exists = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'papers_fts'
        """
    ).fetchone()
    if exists is None:
        raise SearchError(
            "search index is missing; run `python -m openpaper "
            "build-search-index` first"
        )


def _require_author_schema(connection: sqlite3.Connection) -> None:
    exists = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'paper_authors'
        """
    ).fetchone()
    if exists is None:
        raise SearchError(
            "author metadata is missing; run `python -m openpaper "
            "fetch-dblp-authors` first"
        )
