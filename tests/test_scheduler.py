from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

from openpaper.dblp import upsert_sqlite
from openpaper.scheduler import run_metadata_sync
from openpaper.settings import get_system_settings, update_system_settings


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "venues.json"


def _paper(key: str, title: str) -> dict[str, object]:
    return {
        "dblp_key": key,
        "title": title,
        "venue": "ASPLOS",
        "venue_name": (
            "International Conference on Architectural Support for "
            "Programming Languages and Operating Systems"
        ),
        "area": "architecture",
        "tier": "core",
        "publication_type": "conference",
        "year": 2026,
        "publication_year": 2026,
        "event_year": 2026,
        "doi": None,
        "dblp_url": f"https://dblp.org/rec/{key}",
        "toc_url": "https://dblp.org/db/conf/asplos/asplos2026",
        "document_url": None,
        "abstract": None,
        "abstract_source": None,
        "metadata_source": "dblp",
        "is_in_scope": 1,
        "scope_reason": "main_proceedings",
    }


@patch("openpaper.scheduler.request_job")
@patch("openpaper.scheduler.backup_database")
@patch("openpaper.scheduler.fetch_year_authors")
@patch("openpaper.scheduler.fetch_year")
@patch("openpaper.scheduler.sync_prepublication_sources")
def test_metadata_sync_only_fetches_authors_for_new_papers(
    prepublication_mock,
    fetch_year_mock,
    fetch_authors_mock,
    backup_mock,
    request_job_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    existing = _paper("conf/asplos/Existing26", "Existing paper")
    new = _paper("conf/asplos/New26", "New paper")
    upsert_sqlite(database, [existing])

    current = get_system_settings(database, CONFIG_PATH)
    update_system_settings(
        database,
        CONFIG_PATH,
        {
            "revision": current["settings"]["revision"],
            "data_start_year": 2026,
            "data_end_mode": "fixed",
            "data_end_year": 2026,
            "enabled_sources": ["ASPLOS"],
        },
    )
    fetch_year_mock.return_value = [existing, new]
    fetch_authors_mock.return_value = {
        existing["dblp_key"]: [
            {
                "position": 1,
                "name": "Existing Author",
                "dblp_pid": "1/1",
                "orcid": None,
            }
        ],
        new["dblp_key"]: [
            {
                "position": 1,
                "name": "New Author",
                "dblp_pid": "2/2",
                "orcid": None,
            }
        ],
    }
    backup_mock.return_value = tmp_path / "backup.sqlite3"
    request_job_mock.return_value = {
        "request_id": "request-1",
        "job_type": "abstract_retry",
        "status": "pending",
    }
    prepublication_mock.return_value = {
        "runs": [],
        "fetched": 0,
        "inserted": 0,
        "updated": 0,
        "errors": [],
    }

    result = run_metadata_sync(
        database,
        CONFIG_PATH,
        data_directory=tmp_path,
    )

    connection = sqlite3.connect(database)
    author_rows = connection.execute(
        """
        SELECT p.dblp_key, COUNT(pa.position)
        FROM papers AS p
        LEFT JOIN paper_authors AS pa ON pa.dblp_key = p.dblp_key
        GROUP BY p.dblp_key
        ORDER BY p.dblp_key
        """
    ).fetchall()
    connection.close()

    assert result["years"] == [2026]
    assert result["new_papers"] == 1
    assert author_rows == [
        ("conf/asplos/Existing26", 0),
        ("conf/asplos/New26", 1),
    ]
    request_job_mock.assert_called_once_with(database, "abstract_retry")
