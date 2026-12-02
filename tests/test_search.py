import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from openpaper.affiliations import (
    apply_openalex_affiliation_batch,
    ensure_affiliation_schema,
    match_authors,
    normalize_person_name,
)
from openpaper.activity import ensure_activity_schema
from openpaper.favorites import (
    create_favorite_folder,
    delete_favorite_folder,
    ensure_favorite_schema,
    get_favorite_folders,
    rename_favorite_folder,
    set_favorite,
)
from openpaper.publications import _rekey_paper
from openpaper.search import (
    SearchError,
    _weighted_choice,
    _year_weight,
    build_fts_query,
    build_keyword_fts_query,
    ensure_search_schema,
    get_favorite_papers,
    get_paper,
    get_random_paper,
    get_search_facets,
    search_papers,
)
from openpaper.settings import (
    SettingsError,
    get_daily_update_digest,
    get_job_status,
    get_system_settings,
    request_job,
    update_system_settings,
)
from openpaper.web import create_app


def _create_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE papers (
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
            dblp_url TEXT NOT NULL,
            toc_url TEXT,
            document_url TEXT,
            abstract TEXT,
            abstract_source TEXT,
            metadata_source TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            abstract_status TEXT NOT NULL DEFAULT 'pending',
            abstract_source_url TEXT,
            source_paper_id TEXT,
            match_method TEXT,
            match_confidence REAL,
            abstract_fetched_at TEXT,
            last_error TEXT,
            authors_json TEXT,
            author_names TEXT,
            doi_source TEXT,
            pdf_url TEXT,
            track TEXT,
            is_in_scope INTEGER NOT NULL DEFAULT 1,
            scope_reason TEXT NOT NULL DEFAULT 'main_proceedings'
        );
        """
    )
    papers = [
        (
            "conf/ccs/Example24",
            "Trusted Execution for Secure Machine Learning.",
            "CCS",
            "ACM Conference on Computer and Communications Security",
            "security",
            2024,
            "Alice Smith, Bob Li",
            "A trusted execution environment protects model inference.",
            1,
        ),
        (
            "conf/icml/Example23",
            "Efficient Representation Learning.",
            "ICML",
            "International Conference on Machine Learning",
            "ai",
            2023,
            "Carla Jones",
            "We study efficient neural representations.",
            1,
        ),
        (
            "conf/ccs/Workshop24",
            "Workshop Front Matter.",
            "CCS",
            "ACM Conference on Computer and Communications Security",
            "security",
            2024,
            "Editor Person",
            "Trusted execution workshop notes.",
            0,
        ),
    ]
    for (
        key,
        title,
        venue,
        venue_name,
        area,
        year,
        author_names,
        abstract,
        is_in_scope,
    ) in papers:
        authors = [
            {"position": index + 1, "name": name}
            for index, name in enumerate(author_names.split(", "))
        ]
        connection.execute(
            """
            INSERT INTO papers (
                dblp_key, title, venue, venue_name, area, tier,
                year, publication_year, doi, dblp_url,
                document_url, abstract, abstract_source,
                metadata_source, updated_at, abstract_status,
                abstract_source_url, authors_json, author_names,
                pdf_url, is_in_scope, scope_reason
            ) VALUES (
                ?, ?, ?, ?, ?, 'top', ?, ?, NULL, ?,
                NULL, ?, 'test', 'dblp', '2026-01-01T00:00:00Z',
                'found', NULL, ?, ?, NULL, ?, ?
            )
            """,
            (
                key,
                title,
                venue,
                venue_name,
                area,
                year,
                year,
                f"https://dblp.org/rec/{key}",
                abstract,
                json.dumps(authors),
                author_names,
                is_in_scope,
                (
                    "main_proceedings"
                    if is_in_scope
                    else "associated_proceedings"
                ),
            ),
        )
    connection.commit()
    connection.close()


def _populate_author_tables(path: Path) -> None:
    connection = sqlite3.connect(path)
    with connection:
        ensure_affiliation_schema(connection)
        rows = connection.execute(
            "SELECT dblp_key, authors_json FROM papers"
        ).fetchall()
        for dblp_key, authors_json in rows:
            for author in json.loads(authors_json):
                pid = (
                    author.get("dblp_pid")
                    or f"test/{dblp_key}/{author['position']}"
                )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO authors (
                        dblp_pid, name, orcid
                    ) VALUES (?, ?, NULL)
                    """,
                    (pid, author["name"]),
                )
                connection.execute(
                    """
                    INSERT INTO paper_authors (
                        dblp_key, position, dblp_pid, name, orcid
                    ) VALUES (?, ?, ?, ?, NULL)
                    """,
                    (
                        dblp_key,
                        author["position"],
                        pid,
                        author["name"],
                    ),
                )
    connection.close()


def test_build_fts_query_is_safe_and_prefix_matched() -> None:
    assert build_fts_query('  TEE / "hard-ware"  ') == (
        '"TEE"* AND "hard-ware"*'
    )
    assert build_fts_query("   ") == ""
    assert build_keyword_fts_query("secure TEE") == (
        '{title abstract} : ("secure"* AND "TEE"*)'
    )


def test_search_papers_uses_text_year_and_venue_filters(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    summary = ensure_search_schema(database)

    assert summary["indexed_papers"] == 2
    result = search_papers(
        database,
        query="trusted execution",
        year=2024,
        venues=["ccs"],
    )

    assert result["total"] == 1
    assert result["items"][0]["dblp_key"] == "conf/ccs/Example24"
    assert result["items"][0]["authors"][0]["name"] == "Alice Smith"
    assert "\u0001" in result["items"][0]["title_snippet"]
    assert result["items"][0]["abstract"] is not None


def test_source_filter_preserves_spaces_and_matches_case_insensitively(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            UPDATE papers
            SET venue = ?,
                venue_name = ?
            WHERE dblp_key = ?
            """,
            (
                "USENIX Security",
                "USENIX Security Symposium",
                "conf/ccs/Example24",
            ),
        )
    connection.close()
    ensure_search_schema(database)

    exact = search_papers(
        database,
        venues=["USENIX Security"],
    )
    lowercase = search_papers(
        database,
        venues=["usenix security"],
    )

    assert exact["total"] == 1
    assert exact["items"][0]["venue"] == "USENIX Security"
    assert exact["venues"] == ["USENIX Security"]
    assert lowercase["total"] == 1


def test_keyword_search_excludes_authors_and_out_of_scope_papers(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    ensure_search_schema(database)

    author_result = search_papers(database, query="Smith")
    workshop_result = search_papers(database, query="workshop")

    assert author_result["total"] == 0
    assert workshop_result["total"] == 0


def test_author_search_is_suffix_aware_and_matches_one_author(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            UPDATE papers
            SET author_names = ?,
                authors_json = ?
            WHERE dblp_key = 'conf/ccs/Example24'
            """,
            (
                "Tong Sun 0001, Bob Li",
                json.dumps(
                    [
                        {"position": 1, "name": "Tong Sun 0001"},
                        {"position": 2, "name": "Bob Li"},
                    ]
                ),
            ),
        )
        connection.execute(
            """
            UPDATE papers
            SET author_names = ?,
                authors_json = ?
            WHERE dblp_key = 'conf/icml/Example23'
            """,
            (
                "Tong Sun 0006",
                json.dumps(
                    [{"position": 1, "name": "Tong Sun 0006"}]
                ),
            ),
        )
    connection.close()
    _populate_author_tables(database)
    ensure_search_schema(database)

    base_result = search_papers(
        database,
        query="  Tong   Sun  ",
        mode="author",
    )
    numbered_result = search_papers(
        database,
        query="Tong Sun 0006",
        mode="author",
    )
    partial_result = search_papers(
        database,
        query="Sun",
        mode="author",
    )
    multiple_authors_result = search_papers(
        database,
        query="Tong Sun, Bob Li",
        mode="author",
    )

    assert base_result["mode"] == "author"
    assert base_result["total"] == 2
    assert {
        author["name"]
        for item in base_result["items"]
        for author in item["matched_authors"]
    } == {"Tong Sun 0001", "Tong Sun 0006"}
    assert numbered_result["total"] == 1
    assert numbered_result["items"][0]["dblp_key"] == (
        "conf/icml/Example23"
    )
    assert numbered_result["items"][0]["matched_authors"][0]["name"] == (
        "Tong Sun 0006"
    )
    assert partial_result["total"] == 0
    assert multiple_authors_result["total"] == 0


def test_author_search_requires_author_metadata(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)

    with pytest.raises(SearchError, match="author metadata is missing"):
        search_papers(database, query="Alice Smith", mode="author")


def test_filter_only_search_and_facets(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    ensure_search_schema(database)

    result = search_papers(database, year=2023)
    facets = get_search_facets(database)

    assert result["total"] == 1
    assert result["items"][0]["venue"] == "ICML"
    assert facets["years"] == [2024, 2023]
    assert facets["total_papers"] == 2
    assert [venue["id"] for venue in facets["venues"]] == ["ICML", "CCS"]
    assert all(
        venue["publication_type"] == "conference"
        for venue in facets["venues"]
    )
    assert facets["with_abstract"] == 2
    connection = sqlite3.connect(database)
    try:
        facet_index = [
            row[2]
            for row in connection.execute(
                "PRAGMA index_info(idx_papers_facets)"
            )
        ]
        random_index = [
            row[2]
            for row in connection.execute(
                "PRAGMA index_info(idx_papers_random_candidates)"
            )
        ]
    finally:
        connection.close()
    assert facet_index == [
        "is_in_scope",
        "year",
        "venue",
        "area",
        "venue_name",
        "abstract_status",
    ]
    assert random_index == [
        "is_in_scope",
        "abstract_status",
        "year",
        "venue",
    ]


def test_recent_update_sort_uses_shanghai_day_for_badges(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    inside_timestamp = "2026-08-29T01:00:00+00:00"
    before_timestamp = "2026-08-28T15:59:59+00:00"
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            UPDATE papers
            SET content_updated_at = ?
            WHERE dblp_key = 'conf/ccs/Example24'
            """,
            (inside_timestamp,),
        )
        connection.execute(
            """
            UPDATE papers
            SET title = 'Trusted Execution Legacy Reference',
                abstract = 'Trusted execution legacy reference.',
                author_names = 'Alice Smith',
                authors_json = ?,
                is_in_scope = 1,
                scope_reason = 'main_proceedings'
            WHERE dblp_key = 'conf/ccs/Workshop24'
            """,
            (json.dumps([{"position": 1, "name": "Alice Smith"}]),),
        )
        connection.execute(
            """
            UPDATE papers
            SET content_updated_at = ?
            WHERE dblp_key = 'conf/ccs/Workshop24'
            """,
            (before_timestamp,),
        )
    connection.close()
    _populate_author_tables(database)
    ensure_search_schema(database, rebuild=True)
    now = datetime(
        2026,
        8,
        29,
        12,
        0,
        tzinfo=timezone(timedelta(hours=8)),
    )

    facets = get_search_facets(database, now=now)
    ccs = next(item for item in facets["venues"] if item["id"] == "CCS")
    unqueried = search_papers(database, venues=["CCS"], now=now, sort="updated")
    keyword = search_papers(
        database,
        query="trusted execution",
        venues=["CCS"],
        now=now,
        sort="updated",
    )
    author = search_papers(
        database,
        query="Alice Smith",
        mode="author",
        venues=["CCS"],
        now=now,
        sort="updated",
    )

    assert ccs["updated_today"] is True
    assert ccs["today_update_count"] == 1
    for result in (unqueried, keyword, author):
        assert result["items"][0]["dblp_key"] == "conf/ccs/Example24"
        assert result["items"][0]["updated_today"] is True
        assert result["items"][0]["content_updated_at"] == inside_timestamp
        assert result["items"][1]["updated_today"] is False

    next_day = now + timedelta(days=1)
    next_facets = get_search_facets(database, now=next_day)
    next_ccs = next(
        item for item in next_facets["venues"] if item["id"] == "CCS"
    )
    assert next_ccs["updated_today"] is False
    assert next_ccs["today_update_count"] == 0


@pytest.fixture
def sorting_database(tmp_path: Path) -> Path:
    database = tmp_path / "sorting.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    with sqlite3.connect(database) as connection:
        for key, title, year, updated in (
            ("conf/ccs/Example24", "Trusted Execution", 2021, "2026-12-01T10:00:00+08:00"),
            ("conf/icml/Example23", "Resource Management", 2025, "2026-12-01T01:30:00Z"),
            ("conf/ccs/Workshop24", "Operating Systems", 2023, "2026-12-02T00:00:00Z"),
        ):
            connection.execute(
                """
                UPDATE papers SET title = ?, year = ?, publication_year = ?,
                    content_updated_at = ?, abstract = 'We study trusted execution.',
                    venue = 'CCS', area = 'security', author_names = 'Alice Smith',
                    authors_json = ?, is_in_scope = 1, scope_reason = 'main_proceedings',
                    record_type = 'research'
                WHERE dblp_key = ?
                """,
                (title, year, year, updated,
                 json.dumps([{"position": 1, "name": "Alice Smith"}]), key),
            )
            # Content triggers intentionally timestamp real edits. Set the
            # historical update time separately after preparing the content.
            connection.execute(
                "UPDATE papers SET content_updated_at = ? WHERE dblp_key = ?",
                (updated, key),
            )
    _populate_author_tables(database)
    ensure_search_schema(database, rebuild=True)
    return database


@pytest.mark.parametrize("venues", [[], ["CCS"]])
def test_keyword_relevance_is_not_overridden_by_recent_updates(
    sorting_database: Path, venues: list[str],
) -> None:
    result = search_papers(
        sorting_database, query="trusted execution", venues=venues,
        now=datetime(2026, 12, 2, 5, tzinfo=timezone.utc),
    )
    assert result["sort"] == "relevance"
    assert result["items"][0]["title"] == "Trusted Execution"
    assert result["items"][0]["year"] == 2021
    assert result["items"][0]["updated_today"] is False


@pytest.mark.parametrize("mode,query", [
    ("keyword", "trusted execution"), ("keyword", ""), ("author", "Alice Smith"),
])
@pytest.mark.parametrize("sort,years", [
    ("year_desc", [2025, 2023, 2021]),
    ("year_asc", [2021, 2023, 2025]),
    ("updated", [2023, 2021, 2025]),
])
def test_search_sorts_and_pagination_agree_across_modes(
    sorting_database: Path, mode: str, query: str, sort: str, years: list[int],
) -> None:
    result = search_papers(
        sorting_database, query=query, mode=mode, venues=["CCS"], sort=sort,
    )
    assert result["sort"] == sort
    assert [item["year"] for item in result["items"]] == years
    second_page = search_papers(
        sorting_database, query=query, mode=mode, venues=["CCS"], sort=sort,
        page_size=1, page=2,
    )
    assert second_page["total"] == 3
    assert second_page["items"][0]["paper_id"] == result["items"][1]["paper_id"]


def test_sort_defaults_fallback_and_api_validation(sorting_database: Path) -> None:
    from fastapi.testclient import TestClient

    assert search_papers(sorting_database)["sort"] == "year_desc"
    assert search_papers(sorting_database, sort="relevance")["sort"] == "year_desc"
    assert search_papers(sorting_database, query="!!!", sort="relevance")["sort"] == "year_desc"
    assert search_papers(sorting_database, mode="author", query="Alice Smith", sort="relevance")["sort"] == "year_desc"
    client = TestClient(create_app(database_path=sorting_database))
    response = client.get("/api/search", params={"sort": "year_asc", "venue": "CCS"})
    assert response.status_code == 200
    assert response.json()["sort"] == "year_asc"
    assert [item["year"] for item in response.json()["items"]] == [2021, 2023, 2025]
    invalid = client.get("/api/search", params={"sort": "year; DROP TABLE papers"})
    assert invalid.status_code == 400
    assert search_papers(sorting_database)["total"] == 3


def test_random_paper_has_abstract_and_respects_settings(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    ensure_search_schema(database)
    config = Path("config/venues.json")
    settings = get_system_settings(database, config)

    update_system_settings(
        database,
        config,
        {
            "revision": settings["settings"]["revision"],
            "data_start_year": 2024,
            "data_end_mode": "fixed",
            "data_end_year": 2024,
            "enabled_sources": ["CCS"],
        },
    )
    random_paper = get_random_paper(database)
    facets = get_search_facets(database)

    assert random_paper is not None
    assert random_paper["dblp_key"] == "conf/ccs/Example24"
    assert random_paper["abstract"]
    assert facets["years"] == [2024]
    assert [venue["id"] for venue in facets["venues"]] == ["CCS"]


class StubRandom:
    def __init__(self, values: list[float], offset: int = 0) -> None:
        self.values = iter(values)
        self.offset = offset

    def random(self) -> float:
        return next(self.values)

    def randrange(self, stop: int) -> int:
        assert 0 <= self.offset < stop
        return self.offset


def test_year_weight_has_neutral_and_sixteen_to_one_endpoints() -> None:
    assert _year_weight(
        2020,
        minimum_year=2020,
        maximum_year=2026,
        bias=0.5,
    ) == 1.0
    newest = _year_weight(
        2026,
        minimum_year=2020,
        maximum_year=2026,
        bias=1.0,
    )
    oldest = _year_weight(
        2020,
        minimum_year=2020,
        maximum_year=2026,
        bias=1.0,
    )
    assert newest / oldest == pytest.approx(16.0)
    assert _year_weight(
        2020,
        minimum_year=2026,
        maximum_year=2026,
        bias=1.0,
    ) == 1.0


def test_weighted_choice_honors_boundaries_and_zero_weights() -> None:
    items = [("small", 0.0), ("first", 0.2), ("second", 0.8)]
    assert _weighted_choice(items, StubRandom([0.0])) == "first"
    assert _weighted_choice(items, StubRandom([0.999])) == "second"


def _add_provisional_ccs_paper(database: Path) -> None:
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            INSERT INTO papers (
                dblp_key, paper_id, title, venue, venue_name, area, tier,
                year, publication_year, event_year, dblp_url, abstract,
                abstract_source, metadata_source, updated_at,
                abstract_status, author_names, is_in_scope, scope_reason,
                publication_status
            ) VALUES (
                'local/op_recent_ccs', 'op_recent_ccs',
                'A Current Provisional Security Paper', 'CCS',
                'ACM Conference on Computer and Communications Security',
                'security', 'top', 2026, 2026, 2026, '',
                'A current official abstract.', 'ccs_prepublication',
                'ccs_prepublication', '2026-08-20T00:00:00+00:00',
                'found', 'Recent Author', 1, 'main_proceedings',
                'provisional'
            )
            """
        )
    connection.close()


def _add_extra_ccs_candidates(database: Path, count: int) -> None:
    connection = sqlite3.connect(database)
    with connection:
        for index in range(count):
            connection.execute(
                """
                INSERT INTO papers (
                    dblp_key, title, venue, venue_name, area, tier,
                    year, publication_year, doi, dblp_url,
                    document_url, abstract, abstract_source,
                    metadata_source, updated_at, abstract_status,
                    abstract_source_url, authors_json, author_names,
                    pdf_url, is_in_scope, scope_reason
                )
                SELECT ?, title || ?, venue, venue_name, area, tier,
                       year, publication_year, doi, ?,
                       document_url, abstract, abstract_source,
                       metadata_source, updated_at, abstract_status,
                       abstract_source_url, authors_json, author_names,
                       pdf_url, is_in_scope, scope_reason
                FROM papers
                WHERE dblp_key = 'conf/ccs/Example24'
                """,
                (
                    f"conf/ccs/Extra{index}",
                    f" Extra {index}",
                    f"https://dblp.org/rec/conf/ccs/Extra{index}",
                ),
            )
    connection.close()


def test_random_paper_uses_venue_weights_independent_of_counts(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _add_extra_ccs_candidates(database, 4)
    ensure_search_schema(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    weights = _recommendation_weights(current, 0.0)
    weights["CCS"] = 1.0
    weights["ICML"] = 1.0
    update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "data_start_year": 2023,
            "data_end_mode": "fixed",
            "data_end_year": 2024,
            "enabled_sources": ["CCS", "ICML"],
            "recommendation_weights": weights,
        },
    )

    paper = get_random_paper(database, rng=StubRandom([0.75, 0.0]))

    assert paper is not None
    assert paper["venue"] == "ICML"


def test_recent_bias_includes_current_year_provisional_paper(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    _add_provisional_ccs_paper(database)
    weights = _recommendation_weights(current, 0.0)
    weights["CCS"] = 1.0
    update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "data_start_year": 2024,
            "data_end_mode": "fixed",
            "data_end_year": 2026,
            "enabled_sources": ["CCS"],
            "recommendation_year_bias": 1.0,
            "recommendation_weights": weights,
        },
    )

    paper = get_random_paper(
        database,
        rng=StubRandom([0.0, 0.999], offset=0),
    )

    assert paper is not None
    assert paper["year"] == 2026
    assert paper["publication_status"] == "provisional"


@pytest.mark.parametrize(
    ("table_name", "column_name", "where_clause", "stored_value"),
    [
        (
            "system_settings",
            "recommendation_year_bias",
            "settings_id = 1",
            "garbage",
        ),
        (
            "source_settings",
            "recommendation_weight",
            "source_id = 'CCS'",
            "garbage",
        ),
        (
            "system_settings",
            "recommendation_year_bias",
            "settings_id = 1",
            1.1,
        ),
        (
            "source_settings",
            "recommendation_weight",
            "source_id = 'CCS'",
            0.25,
        ),
    ],
)
def test_random_paper_rejects_invalid_persisted_preferences(
    tmp_path: Path,
    table_name: str,
    column_name: str,
    where_clause: str,
    stored_value: Any,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    get_system_settings(database, Path("config/venues.json"))
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            f"""
            UPDATE {table_name}
            SET {column_name} = ?
            WHERE {where_clause}
            """,
            (stored_value,),
        )
    connection.close()

    with pytest.raises(
        SearchError,
        match=f"invalid persisted {column_name}",
    ):
        get_random_paper(database)


def _create_legacy_settings_schema(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE system_settings (
            settings_id INTEGER PRIMARY KEY CHECK (settings_id = 1),
            data_start_year INTEGER NOT NULL,
            data_end_mode TEXT NOT NULL,
            data_end_year INTEGER,
            auto_metadata INTEGER NOT NULL DEFAULT 1,
            metadata_interval_hours INTEGER NOT NULL DEFAULT 24,
            auto_abstracts INTEGER NOT NULL DEFAULT 1,
            abstract_retry_days INTEGER NOT NULL DEFAULT 7,
            abstract_interval_hours INTEGER NOT NULL DEFAULT 168,
            auto_affiliations INTEGER NOT NULL DEFAULT 1,
            affiliation_interval_hours INTEGER NOT NULL DEFAULT 168,
            update_hour INTEGER NOT NULL DEFAULT 3,
            timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            revision INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE source_settings (
            source_id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            publication_type TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO system_settings (
            settings_id, data_start_year, data_end_mode, data_end_year,
            updated_at
        ) VALUES (1, 2020, 'current', NULL, '2026-01-01T00:00:00+00:00');
        INSERT INTO source_settings (
            source_id, enabled, publication_type, updated_at
        ) VALUES ('CCS', 1, 'conference', '2026-01-01T00:00:00+00:00');
        """
    )
    connection.commit()
    connection.close()


def test_recommendation_defaults_migrate_legacy_settings(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _create_legacy_settings_schema(database)

    first = get_system_settings(database, Path("config/venues.json"))
    second = get_system_settings(database, Path("config/venues.json"))

    connection = sqlite3.connect(database)
    system_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(system_settings)")
    }
    source_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(source_settings)")
    }
    connection.close()
    assert first["settings"]["recommendation_year_bias"] == 0.5
    assert all(
        source["recommendation_weight"] == 1.0
        for source in first["sources"]
    )
    assert second == first
    assert "recommendation_year_bias" in system_columns
    assert "recommendation_weight" in source_columns


def _recommendation_weights(
    settings: dict[str, Any],
    value: float,
) -> dict[str, float]:
    return {source["id"]: value for source in settings["sources"]}


def test_recommendation_preferences_round_trip(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    weights = _recommendation_weights(current, 1.0)
    weights["NeurIPS"] = 0.2
    weights["USENIX Security"] = 0.0

    updated = update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "recommendation_year_bias": 0.8,
            "recommendation_weights": weights,
        },
    )

    by_id = {source["id"]: source for source in updated["sources"]}
    assert updated["settings"]["recommendation_year_bias"] == 0.8
    assert by_id["NeurIPS"]["recommendation_weight"] == 0.2
    assert by_id["USENIX Security"]["recommendation_weight"] == 0.0
    assert by_id["USENIX Security"]["enabled"] is True


def test_recommendation_update_rejects_stale_revision(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    updated = update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "recommendation_year_bias": 0.6,
        },
    )

    with pytest.raises(SettingsError, match="changed by another request"):
        update_system_settings(
            database,
            config,
            {
                "revision": current["settings"]["revision"],
                "recommendation_year_bias": 0.9,
            },
        )

    reloaded = get_system_settings(database, config)
    assert reloaded["settings"] == updated["settings"]


def test_recommendation_update_rolls_back_system_and_source_rows(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    weights = _recommendation_weights(current, 0.5)
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            CREATE TRIGGER reject_ccs_recommendation_update
            BEFORE UPDATE OF recommendation_weight ON source_settings
            WHEN NEW.source_id = 'CCS'
            BEGIN
                SELECT RAISE(ABORT, 'forced source update failure');
            END
            """
        )
    connection.close()

    with pytest.raises(sqlite3.IntegrityError, match="forced source"):
        update_system_settings(
            database,
            config,
            {
                "revision": current["settings"]["revision"],
                "recommendation_year_bias": 0.9,
                "recommendation_weights": weights,
            },
        )

    reloaded = get_system_settings(database, config)
    assert reloaded["settings"]["recommendation_year_bias"] == 0.5
    assert reloaded["settings"]["revision"] == current["settings"]["revision"]
    assert all(
        source["recommendation_weight"] == 1.0
        for source in reloaded["sources"]
    )


@pytest.mark.parametrize(
    "value",
    [-0.1, 1.1, 0.25, float("inf"), float("nan"), True],
)
def test_recommendation_year_bias_is_validated(
    tmp_path: Path,
    value: Any,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    with pytest.raises(SettingsError, match="recommendation_year_bias"):
        update_system_settings(
            database,
            config,
            {
                "revision": current["settings"]["revision"],
                "recommendation_year_bias": value,
            },
        )


def test_recommendation_weights_require_complete_nonzero_enabled_map(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    incomplete = _recommendation_weights(current, 1.0)
    incomplete.pop("CCS")
    with pytest.raises(SettingsError, match="every configured source"):
        update_system_settings(
            database,
            config,
            {"recommendation_weights": incomplete},
        )
    with pytest.raises(SettingsError, match="recommendation weight"):
        update_system_settings(
            database,
            config,
            {
                "enabled_sources": ["CCS"],
                "recommendation_weights": _recommendation_weights(
                    current,
                    0.0,
                ),
            },
        )


def test_recommendation_weights_reject_alias_collisions(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    weights = _recommendation_weights(current, 1.0)
    weights["neurips"] = weights.pop("NeurIPS")
    weights["NEURIPS"] = 0.5

    with pytest.raises(SettingsError, match="duplicate source"):
        update_system_settings(
            database,
            config,
            {"recommendation_weights": weights},
        )


def test_recommendation_weights_reject_explicit_null(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    get_system_settings(database, config)

    with pytest.raises(
        SettingsError,
        match="recommendation_weights must be an object",
    ):
        update_system_settings(
            database,
            config,
            {"recommendation_weights": None},
        )


def test_invalid_persisted_recommendation_weight_raises_settings_error(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    get_system_settings(database, config)
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            UPDATE source_settings
            SET recommendation_weight = 'garbage'
            WHERE source_id = 'CCS'
            """
        )
    connection.close()

    with pytest.raises(
        SettingsError,
        match="recommendation weight for CCS must be a number",
    ):
        get_system_settings(database, config)


def test_settings_canonicalize_mixed_case_source_ids(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)

    updated = update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "enabled_sources": [
                "usenix security",
                "NEURIPS",
            ],
        },
    )

    enabled = {
        source["id"]
        for source in updated["sources"]
        if source["enabled"]
    }
    assert enabled == {"USENIX Security", "NeurIPS"}


def test_job_requests_are_deduplicated(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    get_system_settings(database, Path("config/venues.json"))

    first = request_job(database, "abstract_retry")
    second = request_job(database, "abstract_retry")
    status = get_job_status(database)

    assert first["status"] == "pending"
    assert second["status"] == "already_queued"
    assert len(status["pending"]) == 1


def test_daily_update_digest_uses_today_job_results(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    get_system_settings(database, config)
    now = datetime(2026, 7, 27, 2, 0, tzinfo=timezone.utc)

    initial = get_daily_update_digest(
        database,
        config,
        now=now,
    )
    assert initial["date"] == "2026-07-27"
    assert [item["state"] for item in initial["items"]] == [
        "not_run",
        "not_run",
        "not_run",
    ]

    connection = sqlite3.connect(database)
    connection.executemany(
        """
        INSERT INTO job_runs (
            run_id, job_type, trigger_type, status, started_at,
            completed_at, summary_json
        ) VALUES (?, ?, 'scheduled', ?, ?, ?, ?)
        """,
        [
            (
                "metadata-today",
                "metadata_sync",
                "completed",
                "2026-07-27T00:00:00+00:00",
                "2026-07-27T00:10:00+00:00",
                json.dumps({"new_papers": 3}),
            ),
            (
                "abstract-today",
                "abstract_retry",
                "completed",
                "2026-07-27T00:15:00+00:00",
                "2026-07-27T00:20:00+00:00",
                json.dumps({"recovered": 0}),
            ),
            (
                "affiliation-running",
                "affiliation_sync",
                "running",
                "2026-07-27T00:25:00+00:00",
                None,
                None,
            ),
        ],
    )
    connection.commit()
    connection.close()

    digest = get_daily_update_digest(database, config, now=now)
    items = {item["job_type"]: item for item in digest["items"]}

    assert items["metadata_sync"]["state"] == "new"
    assert items["metadata_sync"]["new_count"] == 3
    assert items["metadata_sync"]["has_new"] is True
    assert items["abstract_retry"]["state"] == "none"
    assert items["abstract_retry"]["new_count"] == 0
    assert items["abstract_retry"]["has_new"] is False
    assert items["affiliation_sync"]["state"] == "running"
    assert items["affiliation_sync"]["has_new"] is None

    connection = sqlite3.connect(database)
    connection.execute(
        """
        UPDATE job_runs
        SET status = 'completed',
            completed_at = ?,
            summary_json = ?
        WHERE run_id = 'affiliation-running'
        """,
        (
            "2026-07-27T00:30:00+00:00",
            json.dumps({"results": {"found": 1, "partial": 2}}),
        ),
    )
    connection.commit()
    connection.close()

    completed = get_daily_update_digest(database, config, now=now)
    affiliation = {
        item["job_type"]: item for item in completed["items"]
    }["affiliation_sync"]
    assert affiliation["state"] == "new"
    assert affiliation["new_count"] == 3
    assert affiliation["has_new"] is True


def test_daily_update_digest_reports_partial_metadata_result(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    get_system_settings(database, config)
    now = datetime(2026, 7, 27, 2, 0, tzinfo=timezone.utc)
    connection = sqlite3.connect(database)
    connection.execute(
        """
        INSERT INTO job_runs (
            run_id, job_type, trigger_type, status, started_at,
            completed_at, summary_json
        ) VALUES (
            'metadata-partial', 'metadata_sync', 'scheduled', 'partial',
            '2026-07-27T00:00:00+00:00',
            '2026-07-27T00:10:00+00:00', ?
        )
        """,
        (json.dumps({"new_papers": 3}),),
    )
    connection.commit()
    connection.close()

    digest = get_daily_update_digest(database, config, now=now)
    metadata = {
        item["job_type"]: item for item in digest["items"]
    }["metadata_sync"]
    assert metadata["state"] == "partial"
    assert metadata["new_count"] == 3
    assert metadata["has_new"] is True
    assert metadata["message"] == "发现 3 篇新论文，部分来源同步失败"

    connection = sqlite3.connect(database)
    connection.execute(
        "UPDATE job_runs SET summary_json = ? WHERE run_id = 'metadata-partial'",
        (json.dumps({"new_papers": 0}),),
    )
    connection.commit()
    connection.close()

    digest = get_daily_update_digest(database, config, now=now)
    metadata = {
        item["job_type"]: item for item in digest["items"]
    }["metadata_sync"]
    assert metadata["state"] == "partial"
    assert metadata["new_count"] == 0
    assert metadata["has_new"] is False
    assert metadata["message"] == "未发现新论文，部分来源同步失败"


def test_daily_update_digest_mentions_blocked_metadata_sources(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    get_system_settings(database, config)
    now = datetime(2026, 7, 27, 2, 0, tzinfo=timezone.utc)
    connection = sqlite3.connect(database)
    connection.execute(
        """
        INSERT INTO job_runs (
            run_id, job_type, trigger_type, status, started_at,
            completed_at, summary_json
        ) VALUES (
            'metadata-blocked', 'metadata_sync', 'scheduled', 'completed',
            '2026-07-27T00:00:00+00:00',
            '2026-07-27T00:10:00+00:00', ?
        )
        """,
        (
            json.dumps(
                {
                    "new_papers": 0,
                    "warnings": [
                        {"source": "ccs_prepublication"},
                        {"source": "isca_program"},
                    ],
                }
            ),
        ),
    )
    connection.commit()
    connection.close()

    digest = get_daily_update_digest(database, config, now=now)
    metadata = {
        item["job_type"]: item for item in digest["items"]
    }["metadata_sync"]

    assert metadata["state"] == "none"
    assert "2" in metadata["message"]
    assert "来源" in metadata["message"]


def test_search_index_update_trigger(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    connection = sqlite3.connect(database)
    connection.execute(
        """
        UPDATE papers
        SET abstract = 'A confidential computing paper about enclaves.'
        WHERE dblp_key = 'conf/icml/Example23'
        """
    )
    connection.commit()
    connection.close()

    result = search_papers(database, query="confidential enclaves")
    assert result["total"] == 1
    assert result["items"][0]["venue"] == "ICML"


def test_search_requires_existing_index(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)

    with pytest.raises(SearchError, match="search index is missing"):
        search_papers(database, query="trusted")


def test_favorites_persist_and_survive_dblp_rekey(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    _add_provisional_ccs_paper(database)

    saved = set_favorite(database, "op_recent_ccs", favorite=True)
    repeated = set_favorite(database, "op_recent_ccs", favorite=True)
    connection = sqlite3.connect(database)
    with connection:
        _rekey_paper(
            connection,
            "local/op_recent_ccs",
            "conf/ccs/Rekeyed26",
        )
    connection.close()

    listed = get_favorite_papers(database)
    detail = get_paper(database, "conf/ccs/Rekeyed26")

    assert saved == {
        "paper_id": "op_recent_ccs",
        "is_favorite": True,
        "favorite_folder_id": "default",
        "favorite_folder_name": "默认收藏夹",
    }
    assert repeated == saved
    assert listed["total"] == 1
    assert listed["items"][0]["dblp_key"] == "conf/ccs/Rekeyed26"
    assert listed["items"][0]["is_favorite"] is True
    assert detail is not None
    assert detail["is_favorite"] is True

    removed = set_favorite(database, "op_recent_ccs", favorite=False)
    assert removed == {
        "paper_id": "op_recent_ccs",
        "is_favorite": False,
        "favorite_folder_id": None,
        "favorite_folder_name": None,
    }
    assert get_favorite_papers(database)["items"] == []


def test_legacy_favorites_migrate_into_default_folder(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    paper_id = "op_legacy_favorite"
    connection = sqlite3.connect(database)
    connection.execute(
        "ALTER TABLE papers ADD COLUMN paper_id TEXT"
    )
    connection.execute(
        "UPDATE papers SET paper_id = ? WHERE dblp_key = 'conf/ccs/Example24'",
        (paper_id,),
    )
    connection.execute(
        """
        CREATE TABLE favorites (
            paper_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "INSERT INTO favorites (paper_id, created_at) VALUES (?, ?)",
        (paper_id, "2026-09-09T00:00:00+00:00"),
    )
    connection.commit()
    connection.close()

    connection = sqlite3.connect(database)
    ensure_favorite_schema(connection)
    connection.close()

    folders = get_favorite_folders(database)
    assert folders[0]["folder_id"] == "default"
    assert folders[0]["is_default"] is True
    assert folders[0]["paper_count"] == 1
    favorite = get_favorite_papers(database)
    assert favorite["items"][0]["paper_id"] == paper_id
    assert favorite["items"][0]["favorite_folder_id"] == "default"


def test_favorite_folder_lifecycle_moves_items_back_to_default(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    folder = create_favorite_folder(database, "重点阅读")
    connection = sqlite3.connect(database)
    paper_id = connection.execute(
        "SELECT paper_id FROM papers WHERE dblp_key = 'conf/ccs/Example24'"
    ).fetchone()[0]
    connection.commit()
    connection.close()

    saved = set_favorite(database, paper_id, favorite=True, folder_id=folder["folder_id"])
    assert saved["favorite_folder_id"] == folder["folder_id"]
    assert get_favorite_papers(database, folder_id=folder["folder_id"])["total"] == 1

    renamed = rename_favorite_folder(database, folder["folder_id"], "稍后精读")
    assert renamed["name"] == "稍后精读"
    deleted = delete_favorite_folder(database, folder["folder_id"])
    assert deleted["moved_to_folder_id"] == "default"
    assert get_favorite_papers(database)["items"][0]["favorite_folder_id"] == "default"


def test_favorites_api_supports_folder_selection_and_management(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    client = TestClient(
        create_app(
            database_path=database,
            frontend_path=tmp_path / "frontend",
        )
    )
    paper = client.get("/api/papers/conf/ccs/Example24").json()
    paper_id = paper["paper_id"]

    initial = client.get("/api/favorite-folders")
    created = client.post("/api/favorite-folders", json={"name": "待读"})
    folder_id = created.json()["folder_id"]
    saved = client.put(
        f"/api/favorites/{paper_id}",
        json={"folder_id": folder_id},
    )
    listed = client.get("/api/favorites", params={"folder_id": folder_id})
    renamed = client.patch(
        f"/api/favorite-folders/{folder_id}",
        json={"name": "待读清单"},
    )
    deleted = client.delete(f"/api/favorite-folders/{folder_id}")
    fallback = client.get("/api/favorites", params={"folder_id": "default"})

    assert initial.status_code == 200
    assert initial.json()[0]["is_default"] is True
    assert created.status_code == 201
    assert saved.json()["favorite_folder_id"] == folder_id
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["favorite_folder_name"] == "待读"
    assert renamed.json()["name"] == "待读清单"
    assert deleted.json()["moved_count"] == 1
    assert fallback.json()["total"] == 1


def test_favorites_api_is_idempotent_and_validates_requests(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    ensure_search_schema(database)
    client = TestClient(
        create_app(
            database_path=database,
            frontend_path=tmp_path / "frontend",
        )
    )
    paper = client.get("/api/papers/conf/ccs/Example24").json()
    paper_id = paper["paper_id"]

    first = client.put(f"/api/favorites/{paper_id}")
    repeated = client.put(f"/api/favorites/{paper_id}")
    listed = client.get("/api/favorites")
    searched = client.get(
        "/api/search",
        params={"q": "trusted execution"},
    )
    favorited_detail = client.get("/api/papers/conf/ccs/Example24")
    favorited_random = get_random_paper(
        database,
        rng=StubRandom([0.0, 0.0]),
    )
    missing = client.put("/api/favorites/op_missing")
    bad_page = client.get("/api/favorites", params={"page": 0})
    bad_size = client.get("/api/favorites", params={"page_size": 51})
    removed = client.delete(f"/api/favorites/{paper_id}")
    removed_again = client.delete(f"/api/favorites/{paper_id}")

    assert paper["is_favorite"] is False
    assert first.status_code == 200
    assert repeated.json() == first.json()
    assert first.json() == {
        "paper_id": paper_id,
        "is_favorite": True,
        "favorite_folder_id": "default",
        "favorite_folder_name": "默认收藏夹",
    }
    assert listed.status_code == 200
    assert listed.json()["items"][0]["is_favorite"] is True
    assert searched.json()["items"][0]["is_favorite"] is True
    assert favorited_detail.json()["is_favorite"] is True
    assert favorited_random is not None
    assert favorited_random["is_favorite"] is True
    assert missing.status_code == 404
    assert bad_page.status_code == 400
    assert bad_size.status_code == 400
    assert removed.json() == {
        "paper_id": paper_id,
        "is_favorite": False,
        "favorite_folder_id": None,
        "favorite_folder_name": None,
    }
    assert removed_again.json() == removed.json()


def test_health_reports_missing_database_without_creating_empty_file(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    client = TestClient(create_app(database_path=database, frontend_path=tmp_path / "frontend"))
    assert client.get("/api/health").status_code == 200
    database.rename(tmp_path / "saved.sqlite3")

    response = client.get("/api/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert not database.exists()


def test_health_reports_missing_core_table(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    client = TestClient(create_app(database_path=database, frontend_path=tmp_path / "frontend"))
    connection = sqlite3.connect(database)
    connection.execute("DROP TABLE system_settings")
    connection.close()
    assert client.get("/api/health").status_code == 503


def test_settings_get_endpoints_work_during_another_writer(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    client = TestClient(create_app(database_path=database, frontend_path=tmp_path / "frontend"))
    connection = sqlite3.connect(database, timeout=1)
    schema_version = connection.execute("PRAGMA schema_version").fetchone()[0]
    connection.execute("BEGIN IMMEDIATE")
    try:
        for endpoint in ("/api/settings", "/api/daily-update", "/api/health"):
            assert client.get(endpoint).status_code == 200
        assert connection.execute("PRAGMA schema_version").fetchone()[0] == schema_version
    finally:
        connection.rollback()
        connection.close()


def test_local_web_api(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    ensure_search_schema(database)
    client = TestClient(
        create_app(
            database_path=database,
            frontend_path=tmp_path / "frontend",
        )
    )

    health = client.get("/api/health")
    results = client.get(
        "/api/search",
        params=[
            ("q", "trusted execution"),
            ("year", "2024"),
            ("venue", "CCS"),
        ],
    )
    author_results = client.get(
        "/api/search",
        params={"q": "Alice Smith", "mode": "author"},
    )
    paper = client.get("/api/papers/conf/ccs/Example24")
    random_paper = client.get("/api/papers/random")
    settings = client.get("/api/settings")
    daily_update = client.get("/api/daily-update")
    queued = client.post("/api/jobs/abstract_retry")

    assert health.json() == {"status": "ok"}
    assert results.status_code == 200
    assert results.json()["total"] == 1
    assert author_results.status_code == 200
    assert author_results.json()["mode"] == "author"
    assert author_results.json()["total"] == 1
    assert paper.status_code == 200
    assert paper.json()["title"].startswith("Trusted Execution")
    assert random_paper.status_code == 200
    assert random_paper.headers["cache-control"] == "no-store"
    assert settings.status_code == 200
    settings_payload = settings.json()
    assert settings_payload["settings"]["data_start_year"] == 2020
    assert (
        settings_payload["settings"]["recommendation_year_bias"]
        == 0.5
    )
    assert all(
        source["recommendation_weight"] == 1.0
        for source in settings_payload["sources"]
    )
    weights = {
        source["id"]: 1.0
        for source in settings_payload["sources"]
    }
    weights["CCS"] = 0.4
    saved = client.put(
        "/api/settings",
        json={
            "revision": settings_payload["settings"]["revision"],
            "recommendation_year_bias": 0.9,
            "recommendation_weights": weights,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["settings"]["recommendation_year_bias"] == 0.9
    saved_sources = {
        source["id"]: source for source in saved.json()["sources"]
    }
    assert saved_sources["CCS"]["recommendation_weight"] == 0.4
    assert daily_update.status_code == 200
    assert daily_update.headers["cache-control"] == "no-store"
    assert [item["label"] for item in daily_update.json()["items"]] == [
        "检查新论文",
        "重试缺失摘要",
        "补全作者机构",
    ]
    assert queued.status_code == 200
    assert queued.json()["status"] == "pending"


def test_recommendation_api_validation_and_empty_result(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    ensure_search_schema(database)
    client = TestClient(
        create_app(
            database_path=database,
            frontend_path=tmp_path / "frontend",
        )
    )
    settings = client.get("/api/settings").json()
    zero_weights = {
        source["id"]: 0.0 for source in settings["sources"]
    }

    rejected = client.put(
        "/api/settings",
        json={
            "revision": settings["settings"]["revision"],
            "recommendation_weights": zero_weights,
        },
    )
    assert rejected.status_code == 400

    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            "UPDATE papers SET abstract_status = 'pending'"
        )
    connection.close()
    empty = client.get("/api/papers/random")
    assert empty.status_code == 404
    assert empty.json()["detail"] == (
        "no paper matches the recommendation settings"
    )


def test_frontend_fallback_cannot_escape_frontend_root(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "index.html").write_text("index", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    client = TestClient(
        create_app(
            database_path=database,
            frontend_path=frontend,
        )
    )

    response = client.get("/%2e%2e/secret.txt")

    assert response.status_code == 200
    assert response.text == "index"


def test_settings_ui_exposes_recommendation_sliders() -> None:
    app_source = Path("frontend/src/App.tsx").read_text(encoding="utf-8")
    type_source = Path("frontend/src/types.ts").read_text(encoding="utf-8")
    style_source = Path("frontend/src/styles.css").read_text(
        encoding="utf-8"
    )

    assert "recommendation_weight: number;" in type_source
    assert "recommendation_year_bias: number;" in type_source
    assert "recommendation_weights: Object.fromEntries" in app_source
    assert 'aria-labelledby="recommendation-title"' in app_source
    assert 'type="range"' in app_source
    assert 'step="0.1"' in app_source
    assert "仅影响首页“随机发现”" in app_source
    assert "{!isSettingsPage && <DailyUpdateReminder />}" in app_source
    assert ".recommendation-source-groups" in style_source
    assert ".recommendation-year" in style_source


def test_affiliation_author_matching_preserves_dblp_suffix() -> None:
    assert normalize_person_name("Jiajun Wu 0001") == "jiajun wu"
    matches = match_authors(
        [
            {"position": 1, "name": "Jiajun Wu 0001"},
            {"position": 2, "name": "Alice B. Smith"},
        ],
        [
            {
                "raw_author_name": "Jiajun Wu",
                "author": {"display_name": "Jiajun Wu"},
            },
            {
                "raw_author_name": "Alice Smith",
                "author": {"display_name": "Alice Smith"},
            },
        ],
    )

    assert matches[0][:2] == (0, 1.0)
    assert matches[1][0] == 1
    assert matches[1][1] >= 0.8


def test_affiliations_are_returned_per_author(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    paper = {
        "dblp_key": "conf/ccs/Example24",
        "doi": "10.1234/example",
        "title": "Trusted Execution for Secure Machine Learning.",
        "year": 2024,
        "venue": "CCS",
        "authors_json": json.dumps(
            [
                {"position": 1, "name": "Alice Smith"},
                {"position": 2, "name": "Bob Li"},
            ]
        ),
    }
    work = {
        "id": "https://openalex.org/W123",
        "doi": "https://doi.org/10.1234/example",
        "title": "Trusted Execution for Secure Machine Learning",
        "publication_year": 2024,
        "authorships": [
            {
                "raw_author_name": "Alice Smith",
                "author": {"display_name": "Alice Smith"},
                "institutions": [
                    {
                        "id": "https://openalex.org/I1",
                        "display_name": "Stanford University",
                        "ror": "https://ror.org/00f54p054",
                        "country_code": "US",
                        "type": "education",
                    }
                ],
                "raw_affiliation_strings": [
                    "Department of Computer Science, Stanford University"
                ],
            },
            {
                "raw_author_name": "Bob Li",
                "author": {"display_name": "Bob Li"},
                "institutions": [
                    {
                        "id": "https://openalex.org/I2",
                        "display_name": "MIT",
                        "ror": "https://ror.org/042nb2s44",
                        "country_code": "US",
                        "type": "education",
                    }
                ],
                "raw_affiliation_strings": ["MIT CSAIL"],
            },
        ],
    }

    report = apply_openalex_affiliation_batch(
        database,
        [paper],
        {"10.1234/example": work},
    )
    ensure_search_schema(database)
    result = search_papers(database, query="trusted execution")
    item = result["items"][0]

    assert report["found"] == 1
    assert report["affiliations_stored"] == 2
    assert item["affiliation_status"] == "found"
    assert [value["display_name"] for value in item["institutions"]] == [
        "Stanford University",
        "MIT",
    ]
    assert item["authors"][0]["name"] == "Alice Smith"
    assert item["authors"][0]["affiliations"][0]["ordinal"] == 1
    assert item["authors"][1]["affiliations"][0]["ordinal"] == 2

    work["authorships"][1]["institutions"] = []
    work["authorships"][1]["raw_affiliation_strings"] = []
    partial_report = apply_openalex_affiliation_batch(
        database,
        [paper],
        {"10.1234/example": work},
    )
    partial_item = search_papers(
        database,
        query="trusted execution",
    )["items"][0]

    assert partial_report["partial"] == 1
    assert partial_item["affiliation_status"] == "partial"
    assert len(partial_item["institutions"]) == 1
    assert partial_item["authors"][0]["affiliations"][0]["ordinal"] == 1
    assert partial_item["authors"][1]["affiliations"] == []


def test_affiliation_activity_only_advances_when_displayed_values_change(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    paper = {
        "dblp_key": "conf/ccs/Example24",
        "doi": "10.1234/activity",
        "title": "Trusted Execution for Secure Machine Learning.",
        "year": 2024,
        "venue": "CCS",
        "authors_json": json.dumps(
            [{"position": 1, "name": "Alice Smith"}]
        ),
    }
    work = {
        "id": "https://openalex.org/W-ACTIVITY",
        "title": "Trusted Execution for Secure Machine Learning",
        "publication_year": 2024,
        "authorships": [
            {
                "raw_author_name": "Alice Smith",
                "author": {"display_name": "Alice Smith"},
                "institutions": [
                    {
                        "id": "https://openalex.org/I-ACTIVITY",
                        "display_name": "Example University",
                        "ror": None,
                        "country_code": None,
                        "type": "education",
                    }
                ],
                "raw_affiliation_strings": ["Example University"],
            }
        ],
    }
    connection = sqlite3.connect(database)
    with connection:
        ensure_activity_schema(connection)
        connection.execute(
            "UPDATE papers SET content_updated_at = ? WHERE dblp_key = ?",
            ("2020-01-01T00:00:00+00:00", paper["dblp_key"]),
        )
    connection.close()

    apply_openalex_affiliation_batch(
        database,
        [paper],
        {"10.1234/activity": work},
    )
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            "UPDATE papers SET content_updated_at = ? WHERE dblp_key = ?",
            ("2020-01-02T00:00:00+00:00", paper["dblp_key"]),
        )
    connection.close()

    apply_openalex_affiliation_batch(
        database,
        [paper],
        {"10.1234/activity": work},
    )
    connection = sqlite3.connect(database)
    unchanged = connection.execute(
        "SELECT content_updated_at FROM papers WHERE dblp_key = ?",
        (paper["dblp_key"],),
    ).fetchone()[0]
    connection.close()

    work["authorships"][0]["institutions"][0][
        "display_name"
    ] = "Changed University"
    work["authorships"][0]["raw_affiliation_strings"] = [
        "Changed University"
    ]
    apply_openalex_affiliation_batch(
        database,
        [paper],
        {"10.1234/activity": work},
    )
    connection = sqlite3.connect(database)
    changed = connection.execute(
        "SELECT content_updated_at FROM papers WHERE dblp_key = ?",
        (paper["dblp_key"],),
    ).fetchone()[0]
    connection.close()

    assert unchanged == "2020-01-02T00:00:00+00:00"
    assert changed > unchanged
