from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openpaper.dblp import upsert_authors, upsert_sqlite
from openpaper.export import export_dataset


def paper_record(
    dblp_key: str,
    *,
    is_in_scope: int,
) -> dict[str, object]:
    return {
        "dblp_key": dblp_key,
        "title": f"Paper {dblp_key}.",
        "venue": "NDSS",
        "venue_name": (
            "Network and Distributed System Security Symposium"
        ),
        "area": "security",
        "tier": "core",
        "year": 2024,
        "publication_year": 2024,
        "event_year": 2024,
        "doi": None,
        "dblp_url": f"https://dblp.org/rec/{dblp_key}",
        "toc_url": "https://dblp.org/db/conf/ndss/ndss2024",
        "document_url": f"https://example.test/{dblp_key}",
        "abstract": "An abstract." if is_in_scope else None,
        "abstract_source": "test" if is_in_scope else None,
        "metadata_source": "dblp",
        "is_in_scope": is_in_scope,
        "scope_reason": (
            "main_proceedings"
            if is_in_scope
            else "associated_proceedings"
        ),
    }


class ExportTests(unittest.TestCase):
    def test_export_writes_canonical_and_associated_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = root / "papers.sqlite3"
            upsert_sqlite(
                database,
                [
                    paper_record("conf/ndss/Main24", is_in_scope=1),
                    paper_record(
                        "conf/ndss/Associated24",
                        is_in_scope=0,
                    ),
                ],
            )
            upsert_authors(
                database,
                {
                    "conf/ndss/Main24": [
                        {
                            "position": 1,
                            "name": "Test Author",
                            "dblp_pid": "00/0001",
                            "orcid": None,
                        }
                    ]
                },
            )

            summary = export_dataset(
                database,
                from_year=2024,
                to_year=2024,
                output_directory=root / "dataset",
            )
            papers = [
                json.loads(line)
                for line in (
                    root / "dataset" / "papers.jsonl"
                ).read_text(encoding="utf-8").splitlines()
            ]
            associated = (
                root / "dataset" / "associated_proceedings.jsonl"
            ).read_text(encoding="utf-8").splitlines()

        self.assertEqual(summary["records"]["total"], 1)
        self.assertEqual(
            summary["records"]["associated_proceedings_excluded"],
            1,
        )
        self.assertEqual(summary["records"]["excluded_non_main"], 1)
        self.assertEqual(
            summary["excluded_by_scope_reason"],
            {"associated_proceedings": 1},
        )
        self.assertEqual(len(papers), 1)
        self.assertEqual(papers[0]["authors"][0]["name"], "Test Author")
        self.assertEqual(len(associated), 1)


if __name__ == "__main__":
    unittest.main()
