from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

from openpaper.activity import ensure_activity_schema
from openpaper.dblp import (
    DblpError,
    _upsert_sqlite,
    build_authors_query,
    build_summary,
    build_year_query,
    classify_paper_scope,
    fetch_sparql_json,
    parse_author_results,
    parse_sparql_results,
    upsert_authors,
)
from openpaper.venues import Venue, load_venue_config


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "venues.json"


def binding(value: str) -> dict[str, str]:
    return {"type": "uri", "value": value}


class DblpTests(unittest.TestCase):
    def setUp(self) -> None:
        _, self.venues = load_venue_config(CONFIG_PATH)

    @patch("openpaper.dblp.time.sleep")
    @patch("openpaper.dblp.urllib.request.urlopen")
    def test_truncated_sparql_response_retries_then_raises_dblp_error(
        self,
        urlopen_mock,
        sleep_mock,
    ) -> None:
        urlopen_mock.side_effect = [
            IncompleteRead(b"partial", 12),
            IncompleteRead(b"partial", 12),
        ]

        with self.assertRaisesRegex(
            DblpError,
            "DBLP SPARQL request failed after 2 attempts",
        ):
            fetch_sparql_json("SELECT * WHERE {}", attempts=2)

        self.assertEqual(urlopen_mock.call_count, 2)
        sleep_mock.assert_called_once()

    def test_query_filters_inproceedings_streams_and_year(self) -> None:
        query = build_year_query(self.venues, 2024)

        self.assertIn("?paper a dblp:Inproceedings", query)
        self.assertIn('dblp:yearOfEvent "2024"^^xsd:gYear', query)
        self.assertIn("https://dblp.org/streams/conf/nips", query)
        self.assertIn("https://dblp.org/streams/conf/sp", query)
        self.assertEqual(query.count("https://dblp.org/streams/conf/"), 12)

    def test_author_query_uses_ordered_signatures(self) -> None:
        query = build_authors_query(self.venues, 2024)

        self.assertIn("dblp:AuthorSignature", query)
        self.assertIn("dblp:signatureOrdinal ?ordinal", query)
        self.assertIn("dblp:signatureDblpName ?authorName", query)
        self.assertIn('dblp:yearOfEvent "2024"^^xsd:gYear', query)

    def test_journal_queries_use_article_publication_year(self) -> None:
        journal = Venue(
            acronym="TDSC",
            name="IEEE Transactions on Dependable and Secure Computing",
            area="security",
            tier="core",
            dblp_slug="tdsc",
            publication_type="journal",
            dblp_stream_type="journals",
        )

        metadata_query = build_year_query([journal], 2025)
        authors_query = build_authors_query([journal], 2025)

        self.assertIn("?paper a dblp:Article", metadata_query)
        self.assertIn("?paper a dblp:Article", authors_query)
        self.assertIn(
            "https://dblp.org/streams/journals/tdsc",
            metadata_query,
        )
        self.assertIn(
            'dblp:yearOfPublication "2025"^^xsd:gYear',
            metadata_query,
        )
        self.assertNotIn("dblp:yearOfEvent", authors_query)

    def test_parse_author_results_preserves_order_and_orcid(self) -> None:
        payload = {
            "results": {
                "bindings": [
                    {
                        "paper": binding(
                            "https://dblp.org/rec/conf/isca/Example24"
                        ),
                        "ordinal": {"type": "literal", "value": "2"},
                        "authorName": {
                            "type": "literal",
                            "value": "Second Author",
                        },
                        "author": binding(
                            "https://dblp.org/pid/22/2222"
                        ),
                    },
                    {
                        "paper": binding(
                            "https://dblp.org/rec/conf/isca/Example24"
                        ),
                        "ordinal": {"type": "literal", "value": "1"},
                        "authorName": {
                            "type": "literal",
                            "value": "First Author",
                        },
                        "author": binding(
                            "https://dblp.org/pid/11/1111"
                        ),
                        "orcid": binding(
                            "https://orcid.org/0000-0001-2345-6789"
                        ),
                    },
                ]
            }
        }

        result = parse_author_results(payload)

        authors = result["conf/isca/Example24"]
        self.assertEqual(
            [author["name"] for author in authors],
            ["First Author", "Second Author"],
        )
        self.assertEqual(authors[0]["dblp_pid"], "11/1111")
        self.assertEqual(authors[0]["orcid"], "0000-0001-2345-6789")

    def test_parse_normalizes_record_and_doi(self) -> None:
        payload = {
            "results": {
                "bindings": [
                    {
                        "paper": binding(
                            "https://dblp.org/rec/conf/isca/Example24"
                        ),
                        "stream": binding(
                            "https://dblp.org/streams/conf/isca"
                        ),
                        "title": {
                            "type": "literal",
                            "value": "Example Paper.",
                        },
                        "publicationYear": {
                            "type": "literal",
                            "value": "2024",
                        },
                        "eventYear": {
                            "type": "literal",
                            "value": "2024",
                        },
                        "doi": binding(
                            "https://doi.org/10.1000/EXAMPLE"
                        ),
                        "toc": binding(
                            "https://dblp.org/db/conf/isca/isca2024.html"
                        ),
                    }
                ]
            }
        }

        records = parse_sparql_results(payload, self.venues)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["dblp_key"], "conf/isca/Example24")
        self.assertEqual(records[0]["venue"], "ISCA")
        self.assertEqual(records[0]["doi"], "10.1000/EXAMPLE")
        self.assertIsNone(records[0]["abstract"])

    def test_parse_excludes_only_clear_non_research_content(self) -> None:
        def paper(
            key: str,
            stream: str,
            title: str,
            toc: str,
        ) -> dict[str, dict[str, str]]:
            return {
                "paper": binding(f"https://dblp.org/rec/{key}"),
                "stream": binding(
                    f"https://dblp.org/streams/conf/{stream}"
                ),
                "title": {"type": "literal", "value": title},
                "publicationYear": {"type": "literal", "value": "2025"},
                "eventYear": {"type": "literal", "value": "2025"},
                "toc": binding(toc),
            }

        payload = {
            "results": {
                "bindings": [
                    paper(
                        "conf/ccs/Workshop25",
                        "ccs",
                        "ARTMAN '25: Third Workshop on Trustworthy ML.",
                        "https://dblp.org/db/conf/ccs/ccs2025",
                    ),
                    paper(
                        "conf/sp/Workshop25",
                        "sp",
                        "SecAI '25: First Workshop on Secure AI.",
                        "https://dblp.org/db/conf/sp/sp2025",
                    ),
                    paper(
                        "conf/ccs/Poster25",
                        "ccs",
                        "Poster: A New Security Result.",
                        "https://dblp.org/db/conf/ccs/ccs2025",
                    ),
                    paper(
                        "conf/aaai/Teaching25",
                        "aaai",
                        "A Hands-On Workshop for Teaching AI.",
                        "https://dblp.org/db/conf/aaai/aaai2025",
                    ),
                    paper(
                        "conf/asplos/Keynote25",
                        "asplos",
                        "Computing at Scale (Keynote).",
                        "https://dblp.org/db/conf/asplos/asplos2025",
                    ),
                    paper(
                        "conf/aaai/Reprint25",
                        "aaai",
                        "An Earlier Result (Abstract Reprint).",
                        "https://dblp.org/db/conf/aaai/aaai2025",
                    ),
                ]
            }
        }

        records = {
            record["dblp_key"]: record
            for record in parse_sparql_results(payload, self.venues)
        }

        self.assertEqual(
            records["conf/ccs/Workshop25"]["scope_reason"],
            "workshop_overview",
        )
        self.assertEqual(
            records["conf/sp/Workshop25"]["scope_reason"],
            "workshop_overview",
        )
        self.assertEqual(
            records["conf/asplos/Keynote25"]["scope_reason"],
            "keynote",
        )
        self.assertEqual(
            records["conf/aaai/Reprint25"]["scope_reason"],
            "abstract_reprint",
        )
        self.assertEqual(
            records["conf/ccs/Poster25"]["scope_reason"],
            "main_proceedings",
        )
        self.assertEqual(
            records["conf/aaai/Teaching25"]["scope_reason"],
            "main_proceedings",
        )

    def test_scope_reclassification_supports_dry_run(self) -> None:
        payload = {
            "results": {
                "bindings": [
                    {
                        "paper": binding(
                            "https://dblp.org/rec/conf/ccs/Workshop25"
                        ),
                        "stream": binding(
                            "https://dblp.org/streams/conf/ccs"
                        ),
                        "title": {
                            "type": "literal",
                            "value": (
                                "ARTMAN '25: Third Workshop on "
                                "Trustworthy ML."
                            ),
                        },
                        "publicationYear": {
                            "type": "literal",
                            "value": "2025",
                        },
                        "eventYear": {
                            "type": "literal",
                            "value": "2025",
                        },
                        "toc": binding(
                            "https://dblp.org/db/conf/ccs/ccs2025"
                        ),
                    }
                ]
            }
        }
        record = parse_sparql_results(payload, self.venues)[0]
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            # Seed an old bad row bypassing the new admission gate, so this test
            # still exercises the legacy scope-reclassification command.
            _upsert_sqlite(database, [{**record, "title": "A regular paper", "is_in_scope": 1, "scope_reason": "main_proceedings"}])
            connection = sqlite3.connect(database)
            connection.execute(
                """
                UPDATE papers
                SET title = ?, is_in_scope = 1, scope_reason = 'main_proceedings'
                """, (record["title"],)
            )
            connection.commit()
            connection.close()

            preview = classify_paper_scope(
                CONFIG_PATH,
                database,
                dry_run=True,
            )
            connection = sqlite3.connect(database)
            preview_reason = connection.execute(
                "SELECT scope_reason FROM papers"
            ).fetchone()[0]
            connection.close()

            applied = classify_paper_scope(CONFIG_PATH, database)
            connection = sqlite3.connect(database)
            applied_reason = connection.execute(
                "SELECT scope_reason FROM papers"
            ).fetchone()[0]
            connection.close()

        self.assertEqual(preview["changed_records"], 1)
        self.assertEqual(preview_reason, "main_proceedings")
        self.assertEqual(applied["changed_records"], 1)
        self.assertEqual(applied_reason, "workshop_overview")

    def test_duplicate_optional_rows_are_collapsed(self) -> None:
        base = {
            "paper": binding("https://dblp.org/rec/conf/isca/Example24"),
            "stream": binding("https://dblp.org/streams/conf/isca"),
            "title": {"type": "literal", "value": "Example Paper."},
            "publicationYear": {"type": "literal", "value": "2024"},
        }
        payload = {
            "results": {
                "bindings": [
                    {**base, "documentUrl": binding("https://example.org/b")},
                    {**base, "documentUrl": binding("https://example.org/a")},
                ]
            }
        }

        records = parse_sparql_results(payload, self.venues)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["document_url"], "https://example.org/a")

    def test_summary_reports_empty_venue_years(self) -> None:
        record = {
            "venue": "ISCA",
            "area": "architecture",
            "year": 2024,
            "publication_year": 2024,
            "doi": None,
            "toc_url": "https://example.org/toc",
            "document_url": None,
        }
        summary = build_summary(
            [record],
            self.venues,
            from_year=2024,
            to_year=2024,
            endpoint="https://example.org/sparql",
            output_path=Path("papers.jsonl"),
            sqlite_path=Path("papers.sqlite3"),
        )

        self.assertEqual(summary["total_records"], 1)
        self.assertEqual(
            summary["records_by_venue_and_year"]["ISCA"]["2024"],
            1,
        )
        self.assertEqual(len(summary["empty_venue_years"]), 11)

    def test_sqlite_metadata_refresh_preserves_abstract(self) -> None:
        record = {
            "dblp_key": "conf/isca/Example24",
            "title": "Original title.",
            "venue": "ISCA",
            "venue_name": "International Symposium on Computer Architecture",
            "area": "architecture",
            "tier": "core",
            "year": 2024,
            "publication_year": 2024,
            "event_year": 2024,
            "doi": "10.1000/example",
            "dblp_url": "https://dblp.org/rec/conf/isca/Example24",
            "toc_url": "https://dblp.org/db/conf/isca/isca2024",
            "document_url": "https://doi.org/10.1000/example",
            "abstract": None,
            "abstract_source": None,
            "metadata_source": "dblp",
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            _upsert_sqlite(database, [record])
            connection = sqlite3.connect(database)
            with connection:
                connection.execute(
                    """
                    UPDATE papers
                    SET abstract = ?, abstract_source = ?
                    WHERE dblp_key = ?
                    """,
                    (
                        "A collected abstract.",
                        "publisher",
                        record["dblp_key"],
                    ),
                )
            connection.close()

            _upsert_sqlite(database, [{**record, "title": "Updated title."}])
            connection = sqlite3.connect(database)
            actual = connection.execute(
                """
                SELECT title, abstract, abstract_source
                FROM papers
                WHERE dblp_key = ?
                """,
                (record["dblp_key"],),
            ).fetchone()
            connection.close()

        self.assertEqual(
            actual,
            ("Updated title.", "A collected abstract.", "publisher"),
        )

    def test_content_activity_only_advances_for_visible_changes(self) -> None:
        record = {
            "dblp_key": "conf/isca/Activity24",
            "title": "Original activity title.",
            "venue": "ISCA",
            "venue_name": "International Symposium on Computer Architecture",
            "area": "architecture",
            "tier": "core",
            "year": 2024,
            "publication_year": 2024,
            "event_year": 2024,
            "doi": "10.1000/activity",
            "dblp_url": "https://dblp.org/rec/conf/isca/Activity24",
            "toc_url": "https://dblp.org/db/conf/isca/isca2024",
            "document_url": "https://doi.org/10.1000/activity",
            "abstract": None,
            "abstract_source": None,
            "metadata_source": "dblp",
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            _upsert_sqlite(database, [record])
            connection = sqlite3.connect(database)
            with connection:
                ensure_activity_schema(connection)
                connection.execute(
                    "UPDATE papers SET content_updated_at = ?",
                    ("2020-01-01T00:00:00+00:00",),
                )
            connection.close()

            _upsert_sqlite(database, [record])
            connection = sqlite3.connect(database)
            unchanged = connection.execute(
                "SELECT content_updated_at FROM papers"
            ).fetchone()[0]
            connection.close()

            _upsert_sqlite(
                database,
                [{**record, "title": "Changed activity title."}],
            )
            connection = sqlite3.connect(database)
            changed = connection.execute(
                "SELECT content_updated_at FROM papers"
            ).fetchone()[0]
            connection.close()

        self.assertEqual(unchanged, "2020-01-01T00:00:00+00:00")
        self.assertGreater(changed, unchanged)

    def test_upsert_authors_writes_relations_and_json(self) -> None:
        record = {
            "dblp_key": "conf/isca/Example24",
            "title": "Example.",
            "venue": "ISCA",
            "venue_name": "ISCA",
            "area": "architecture",
            "tier": "core",
            "year": 2024,
            "publication_year": 2024,
            "event_year": 2024,
            "doi": None,
            "dblp_url": "https://dblp.org/rec/conf/isca/Example24",
            "toc_url": None,
            "document_url": None,
            "abstract": None,
            "abstract_source": None,
            "metadata_source": "dblp",
        }
        authors = [
            {
                "position": 1,
                "name": "First Author",
                "dblp_pid": "11/1111",
                "orcid": None,
            }
        ]
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            _upsert_sqlite(database, [record])
            upsert_authors(
                database,
                {"conf/isca/Example24": authors},
            )
            connection = sqlite3.connect(database)
            authors_json, author_names = connection.execute(
                """
                SELECT authors_json, author_names
                FROM papers
                WHERE dblp_key = ?
                """,
                ("conf/isca/Example24",),
            ).fetchone()
            relation_count = connection.execute(
                "SELECT COUNT(*) FROM paper_authors"
            ).fetchone()[0]
            connection.close()

        self.assertEqual(json.loads(authors_json), authors)
        self.assertEqual(author_names, "First Author")
        self.assertEqual(relation_count, 1)


if __name__ == "__main__":
    unittest.main()
