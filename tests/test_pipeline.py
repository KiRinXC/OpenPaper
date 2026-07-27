from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openpaper.dblp import upsert_authors, upsert_sqlite
from openpaper.pipeline import (
    PipelineError,
    resolve_venue,
    run_dataset_pipeline,
)


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "venues.json"


def paper_record(*, abstract: str | None) -> dict[str, object]:
    return {
        "dblp_key": "conf/asplos/Example24",
        "title": "A Complete Example.",
        "venue": "ASPLOS",
        "venue_name": (
            "International Conference on Architectural Support for "
            "Programming Languages and Operating Systems"
        ),
        "area": "architecture",
        "tier": "core",
        "year": 2024,
        "publication_year": 2024,
        "event_year": 2024,
        "doi": "10.1000/example",
        "dblp_url": "https://dblp.org/rec/conf/asplos/Example24",
        "toc_url": "https://dblp.org/db/conf/asplos/asplos2024",
        "document_url": "https://doi.org/10.1000/example",
        "abstract": abstract,
        "abstract_source": "test" if abstract else None,
        "metadata_source": "dblp",
    }


def add_test_author(database: Path) -> None:
    upsert_authors(
        database,
        {
            "conf/asplos/Example24": [
                {
                    "position": 1,
                    "name": "Test Author",
                    "dblp_pid": "00/0001",
                    "orcid": None,
                }
            ]
        },
    )


class PipelineTests(unittest.TestCase):
    def test_resolve_venue_accepts_acronym_and_dblp_slug(self) -> None:
        self.assertEqual(
            resolve_venue(CONFIG_PATH, "ASPLOS").dblp_slug,
            "asplos",
        )
        self.assertEqual(
            resolve_venue(CONFIG_PATH, "uss").acronym,
            "USENIX Security",
        )

    def test_unknown_venue_is_rejected(self) -> None:
        with self.assertRaisesRegex(PipelineError, "unknown venue"):
            resolve_venue(CONFIG_PATH, "missing")

    def test_local_pipeline_exports_scoped_complete_dataset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "papers.sqlite3"
            associated = {
                **paper_record(abstract=None),
                "dblp_key": "conf/asplos/Associated24",
                "title": "Associated Proceedings Record.",
                "is_in_scope": 0,
                "scope_reason": "associated_proceedings",
            }
            upsert_sqlite(
                database,
                [paper_record(abstract="An abstract."), associated],
            )
            add_test_author(database)

            summary = run_dataset_pipeline(
                config_path=CONFIG_PATH,
                database_path=database,
                env_path=root / ".env",
                output_root=root / "datasets",
                venue_selector="asplos",
                year=2024,
                refresh_metadata=False,
                metadata_only=True,
            )

            dataset_path = root / "datasets" / "asplos" / "2024" / "papers.jsonl"
            records = [
                json.loads(line)
                for line in dataset_path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertTrue(summary["complete"])
        self.assertEqual(summary["records"]["total"], 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["abstract"], "An abstract.")

    def test_local_pipeline_writes_missing_abstract_queue(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "papers.sqlite3"
            upsert_sqlite(database, [paper_record(abstract=None)])
            add_test_author(database)

            summary = run_dataset_pipeline(
                config_path=CONFIG_PATH,
                database_path=database,
                env_path=root / ".env",
                output_root=root / "datasets",
                venue_selector="ASPLOS",
                year=2024,
                refresh_metadata=False,
                metadata_only=True,
            )
            missing_path = (
                root
                / "datasets"
                / "asplos"
                / "2024"
                / "missing_abstracts.jsonl"
            )
            missing = missing_path.read_text(encoding="utf-8").splitlines()

        self.assertFalse(summary["complete"])
        self.assertEqual(summary["records"]["missing_abstracts"], 1)
        self.assertEqual(len(missing), 1)


if __name__ == "__main__":
    unittest.main()
