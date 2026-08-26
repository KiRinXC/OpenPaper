from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from openpaper.dblp import DblpError, upsert_authors, upsert_sqlite
from openpaper.scheduler import (
    MetadataSyncError,
    _job_is_due,
    run_job_once,
    run_metadata_sync,
)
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


def _configure_years(database: Path, start: int, end: int) -> None:
    upsert_sqlite(database, [_paper("conf/asplos/Existing26", "Existing")])
    upsert_authors(database, {})
    current = get_system_settings(database, CONFIG_PATH)
    update_system_settings(
        database,
        CONFIG_PATH,
        {
            "revision": current["settings"]["revision"],
            "data_start_year": start,
            "data_end_mode": "fixed",
            "data_end_year": end,
            "enabled_sources": ["ASPLOS"],
        },
    )


def _insert_job_run(
    database: Path,
    *,
    run_id: str,
    job_type: str,
    trigger_type: str,
    status: str,
    completed_at: datetime,
) -> None:
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            INSERT INTO job_runs (
                run_id, job_type, trigger_type, status,
                started_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                job_type,
                trigger_type,
                status,
                completed_at.isoformat(),
                completed_at.isoformat(),
            ),
        )
    connection.close()


def _prepublication_report(*, failed: bool = False) -> dict[str, object]:
    errors = (
        [{"url": "https://example.test/program", "error": "source unavailable"}]
        if failed
        else []
    )
    return {
        "runs": [
            {
                "venue": "ASPLOS",
                "source": "asplos_program",
                "inserted_keys": [],
                "errors": errors,
            }
        ],
        "fetched": 0,
        "inserted": 0,
        "updated": 0,
        "errors": errors,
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


@patch("openpaper.scheduler.sync_prepublication_sources")
@patch("openpaper.scheduler.fetch_year")
def test_metadata_sync_continues_after_dblp_failure(
    fetch_year_mock,
    prepublication_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2025, 2026)
    fetch_year_mock.side_effect = [DblpError("DBLP unavailable"), []]
    prepublication_mock.side_effect = (
        lambda *_args, **_kwargs: _prepublication_report()
    )

    result = run_metadata_sync(
        database,
        CONFIG_PATH,
        data_directory=tmp_path,
    )

    assert prepublication_mock.call_count == 2
    assert result["partial"] is True
    assert result["by_year"]["2025"]["dblp"]["status"] == "failed"
    assert result["by_year"]["2025"]["prepublication"]["status"] == (
        "completed"
    )
    assert result["errors"] == [
        {
            "year": 2025,
            "stage": "dblp",
            "source": "DBLP",
            "message": "DBLP unavailable",
        }
    ]


@patch("openpaper.scheduler.sync_prepublication_sources")
@patch("openpaper.scheduler.fetch_year_authors")
@patch("openpaper.scheduler.fetch_year")
def test_metadata_sync_author_failure_preserves_papers_and_prepublication(
    fetch_year_mock,
    fetch_authors_mock,
    prepublication_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    new = _paper("conf/asplos/New26", "New paper")
    fetch_year_mock.return_value = [new]
    fetch_authors_mock.side_effect = DblpError("authors unavailable")
    prepublication_mock.side_effect = (
        lambda *_args, **_kwargs: _prepublication_report()
    )

    result = run_metadata_sync(
        database,
        CONFIG_PATH,
        data_directory=tmp_path,
    )

    connection = sqlite3.connect(database)
    paper_exists = connection.execute(
        "SELECT 1 FROM papers WHERE dblp_key = ?",
        (new["dblp_key"],),
    ).fetchone()
    connection.close()

    assert paper_exists == (1,)
    assert prepublication_mock.call_count == 1
    assert result["partial"] is True
    assert result["by_year"]["2026"]["authors"]["status"] == "failed"
    assert result["errors"] == [
        {
            "year": 2026,
            "stage": "authors",
            "source": "DBLP",
            "message": "authors unavailable",
        }
    ]


@patch("openpaper.scheduler.sync_prepublication_sources")
@patch("openpaper.scheduler.fetch_year")
def test_metadata_sync_raises_when_all_sources_fail(
    fetch_year_mock,
    prepublication_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    fetch_year_mock.side_effect = DblpError("DBLP unavailable")
    prepublication_mock.return_value = _prepublication_report(failed=True)

    with pytest.raises(MetadataSyncError) as caught:
        run_metadata_sync(
            database,
            CONFIG_PATH,
            data_directory=tmp_path,
        )

    assert caught.value.summary["partial"] is False
    assert caught.value.summary["errors"] == [
        {
            "year": 2026,
            "stage": "dblp",
            "source": "DBLP",
            "message": "DBLP unavailable",
        },
        {
            "year": 2026,
            "stage": "prepublication",
            "venue": "ASPLOS",
            "source": "asplos_program",
            "url": "https://example.test/program",
            "message": "source unavailable",
        },
    ]


@patch("openpaper.scheduler.upsert_sqlite")
@patch("openpaper.scheduler.fetch_year")
def test_metadata_sync_upsert_failure_remains_fatal(
    fetch_year_mock,
    upsert_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    fetch_year_mock.return_value = [_paper("conf/asplos/New26", "New")]
    upsert_mock.side_effect = sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        run_metadata_sync(
            database,
            CONFIG_PATH,
            data_directory=tmp_path,
        )


@patch("openpaper.scheduler.run_metadata_sync")
def test_metadata_job_executor_persists_partial_status(
    run_metadata_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    run_metadata_mock.return_value = {
        "partial": True,
        "errors": [{"stage": "dblp", "message": "unavailable"}],
    }

    result = run_job_once(
        database,
        CONFIG_PATH,
        job_type="metadata_sync",
        data_directory=tmp_path,
    )

    connection = sqlite3.connect(database)
    row = connection.execute(
        "SELECT status, error, summary_json FROM job_runs"
    ).fetchone()
    connection.close()

    assert result["status"] == "partial"
    assert row[0] == "partial"
    assert row[1] is None
    assert json.loads(row[2])["partial"] is True


@patch("openpaper.scheduler.run_metadata_sync")
def test_metadata_job_executor_persists_failed_summary(
    run_metadata_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    summary = {
        "partial": False,
        "errors": [{"stage": "dblp", "message": "unavailable"}],
    }
    run_metadata_mock.side_effect = MetadataSyncError(
        "all applicable metadata sources failed",
        summary,
    )

    with pytest.raises(MetadataSyncError):
        run_job_once(
            database,
            CONFIG_PATH,
            job_type="metadata_sync",
            data_directory=tmp_path,
        )

    connection = sqlite3.connect(database)
    row = connection.execute(
        "SELECT status, error, summary_json FROM job_runs"
    ).fetchone()
    connection.close()

    assert row[0] == "failed"
    assert row[1] == "all applicable metadata sources failed"
    assert json.loads(row[2]) == summary


def test_partial_metadata_job_uses_normal_scheduling_interval(
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    local_now = datetime(2026, 7, 27, 12, 0, tzinfo=timezone.utc)
    completed_at = local_now - timedelta(hours=7)
    _insert_job_run(
        database,
        run_id="partial-run",
        job_type="metadata_sync",
        trigger_type="scheduled",
        status="partial",
        completed_at=completed_at,
    )
    assert not _job_is_due(
        database,
        job_type="metadata_sync",
        interval_hours=24,
        local_now=local_now,
        update_hour=3,
    )

    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            "UPDATE job_runs SET status = 'failed' WHERE run_id = 'partial-run'"
        )
    connection.close()
    assert _job_is_due(
        database,
        job_type="metadata_sync",
        interval_hours=24,
        local_now=local_now,
        update_hour=3,
    )


def test_manual_completion_does_not_postpone_next_daily_run(
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    local_now = datetime(2026, 8, 27, 12, 0, tzinfo=timezone.utc)
    _insert_job_run(
        database,
        run_id="scheduled-yesterday",
        job_type="metadata_sync",
        trigger_type="scheduled",
        status="completed",
        completed_at=datetime(2026, 8, 26, 4, 0, tzinfo=timezone.utc),
    )
    _insert_job_run(
        database,
        run_id="manual-today",
        job_type="metadata_sync",
        trigger_type="manual",
        status="completed",
        completed_at=datetime(2026, 8, 27, 4, 0, tzinfo=timezone.utc),
    )

    assert _job_is_due(
        database,
        job_type="metadata_sync",
        interval_hours=24,
        local_now=local_now,
        update_hour=3,
    )


def test_daily_run_completed_after_anchor_is_not_due(
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    local_now = datetime(2026, 8, 27, 13, 0, tzinfo=timezone.utc)
    _insert_job_run(
        database,
        run_id="scheduled-today",
        job_type="metadata_sync",
        trigger_type="scheduled",
        status="partial",
        completed_at=datetime(2026, 8, 27, 4, 0, tzinfo=timezone.utc),
    )

    assert not _job_is_due(
        database,
        job_type="metadata_sync",
        interval_hours=24,
        local_now=local_now,
        update_hour=3,
    )


def test_failed_daily_run_retries_after_six_hours(
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    failed_at = datetime(2026, 8, 27, 3, 15, tzinfo=timezone.utc)
    _insert_job_run(
        database,
        run_id="scheduled-failed",
        job_type="metadata_sync",
        trigger_type="scheduled",
        status="failed",
        completed_at=failed_at,
    )

    before_retry = datetime(2026, 8, 27, 8, 0, tzinfo=timezone.utc)
    after_retry = datetime(2026, 8, 27, 10, 0, tzinfo=timezone.utc)
    assert not _job_is_due(
        database,
        job_type="metadata_sync",
        interval_hours=24,
        local_now=before_retry,
        update_hour=3,
    )
    assert _job_is_due(
        database,
        job_type="metadata_sync",
        interval_hours=24,
        local_now=after_retry,
        update_hour=3,
    )
