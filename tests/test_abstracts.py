from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpaper.abstracts import (
    _candidate_match,
    AbstractError,
    approve_manual_abstract,
    ensure_abstract_schema,
    fetch_openalex_batch,
    fetch_semantic_scholar_batch,
    fetch_semantic_scholar_venue_records,
    load_env,
    normalize_title,
    reconstruct_abstract,
)


class AbstractTests(unittest.TestCase):
    def test_load_env_does_not_override_existing_value(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            env_path = Path(temporary_directory) / ".env"
            env_path.write_text(
                "OPENPAPER_TEST_SECRET=from-file\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"OPENPAPER_TEST_SECRET": "from-process"},
                clear=False,
            ):
                loaded = load_env(env_path)
                actual = os.environ["OPENPAPER_TEST_SECRET"]

        self.assertEqual(loaded, {"OPENPAPER_TEST_SECRET"})
        self.assertEqual(actual, "from-process")

    def test_title_normalization_and_match(self) -> None:
        self.assertEqual(
            normalize_title("An&nbsp;Example—Paper."),
            "an example paper",
        )
        status, confidence = _candidate_match(
            {
                "title": "An Example Paper.",
                "publication_year": 2024,
            },
            source_title="An Example Paper",
            source_year=2024,
        )
        self.assertEqual(status, "accepted")
        self.assertEqual(confidence, 1.0)

    def test_title_normalization_handles_latex(self) -> None:
        self.assertEqual(
            normalize_title(
                r"PixArt-$\alpha$: Fast $\textit{Training}$"
            ),
            normalize_title("PixArt-α: Fast Training"),
        )
        self.assertEqual(
            normalize_title(r"$\infty$-Diff and G$^2$N$^2$"),
            normalize_title("∞-Diff and G2N2"),
        )
        self.assertEqual(
            normalize_title(
                r"$\mathbb{D}^2$, $\Delta_2$, and \emph{De Novo}"
            ),
            normalize_title("D2, Δ2, and De Novo"),
        )

    def test_reconstruct_openalex_abstract(self) -> None:
        abstract = reconstruct_abstract(
            {
                "A": [0],
                "small": [1],
                "test": [2],
                "works": [3],
            }
        )
        self.assertEqual(abstract, "A small test works")

    def test_schema_migration_adds_audit_columns_and_table(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.execute(
            """
            CREATE TABLE papers (
                dblp_key TEXT PRIMARY KEY,
                abstract TEXT,
                abstract_source TEXT
            )
            """
        )

        ensure_abstract_schema(connection)

        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(papers)")
        }
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        connection.close()

        self.assertIn("abstract_status", columns)
        self.assertIn("match_confidence", columns)
        self.assertIn("abstract_attempts", tables)

    def test_manual_review_persists_abstract_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute(
                """
                CREATE TABLE papers (
                    dblp_key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    doi TEXT,
                    abstract TEXT,
                    abstract_source TEXT,
                    is_in_scope INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            connection.execute(
                """
                INSERT INTO papers (dblp_key, title, doi)
                VALUES ('conf/test/Paper24', 'A Paper.', '10.1/test')
                """
            )
            connection.commit()
            connection.close()

            saved = approve_manual_abstract(
                database,
                dblp_key="conf/test/Paper24",
                abstract="A verified abstract.",
                candidate_source="openalex",
                source_paper_id="W1",
                source_url="https://openalex.org/W1",
                source_title="A Paper",
                candidate_year=2024,
                candidate_doi="10.1/test",
                verification_url="https://doi.org/10.1/test",
                reviewer="test",
                notes="DOI and title verified.",
            )
            connection = sqlite3.connect(database)
            paper = connection.execute(
                """
                SELECT abstract, abstract_source, match_method
                FROM papers WHERE dblp_key = 'conf/test/Paper24'
                """
            ).fetchone()
            review = connection.execute(
                """
                SELECT decision, doi_verified, content_verified
                FROM manual_abstract_reviews
                WHERE dblp_key = 'conf/test/Paper24'
                """
            ).fetchone()
            connection.close()

        self.assertTrue(saved)
        self.assertEqual(
            paper,
            (
                "A verified abstract.",
                "openalex_manual_review",
                "manual_doi_review",
            ),
        )
        self.assertEqual(review, ("approved", 1, 1))

    def test_manual_review_rejects_doi_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute(
                """
                CREATE TABLE papers (
                    dblp_key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    doi TEXT,
                    abstract TEXT,
                    abstract_source TEXT,
                    is_in_scope INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            connection.execute(
                """
                INSERT INTO papers (dblp_key, title, doi)
                VALUES ('conf/test/Paper24', 'A Paper.', '10.1/test')
                """
            )
            connection.commit()
            connection.close()

            with self.assertRaises(AbstractError):
                approve_manual_abstract(
                    database,
                    dblp_key="conf/test/Paper24",
                    abstract="An unverified abstract.",
                    candidate_source="openalex",
                    source_paper_id="W2",
                    source_url="https://openalex.org/W2",
                    source_title="A Paper",
                    candidate_year=2024,
                    candidate_doi="10.1/different",
                    verification_url=(
                        "https://doi.org/10.1/different"
                    ),
                    reviewer="test",
                    notes="Mismatch.",
                )

    @patch("openpaper.abstracts._request_json")
    def test_semantic_scholar_batch_keeps_positional_results(
        self,
        request_json,
    ) -> None:
        request_json.return_value = [
            {
                "paperId": "one",
                "abstract": "First",
                "externalIds": {"DOI": "10.1000/one"},
            },
            None,
        ]

        result = fetch_semantic_scholar_batch(
            ["10.1000/one", "10.1000/two"],
            "test-key",
        )

        self.assertEqual(result[0]["paperId"], "one")
        self.assertIsNone(result[1])
        called_url = request_json.call_args.args[0]
        self.assertNotIn("test-key", called_url)

    @patch("openpaper.abstracts._request_json")
    def test_openalex_batch_maps_normalized_dois(
        self,
        request_json,
    ) -> None:
        request_json.return_value = {
            "results": [
                {
                    "id": "https://openalex.org/W1",
                    "doi": "https://doi.org/10.1000/ONE",
                }
            ]
        }

        result = fetch_openalex_batch(["10.1000/one"], "test-key")

        self.assertEqual(result["10.1000/one"]["id"], "https://openalex.org/W1")

    @patch("openpaper.abstracts._request_json")
    def test_semantic_scholar_bulk_search_uses_venue_and_year(
        self,
        request_json,
    ) -> None:
        request_json.return_value = {
            "total": 1,
            "data": [
                {
                    "paperId": "one",
                    "title": "A Paper",
                    "abstract": "An abstract.",
                }
            ],
        }

        records = fetch_semantic_scholar_venue_records(
            venue_filter="ICLR",
            year=2024,
            api_key="test-key",
        )

        self.assertEqual(len(records), 1)
        called_url = request_json.call_args.args[0]
        self.assertIn("venue=ICLR", called_url)
        self.assertIn("year=2024", called_url)
        self.assertNotIn("test-key", called_url)


if __name__ == "__main__":
    unittest.main()
