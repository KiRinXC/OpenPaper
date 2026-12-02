from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from openpaper.dblp import DblpError, upsert_authors, upsert_sqlite
from openpaper.scheduler import (
    MetadataSyncError,
    _acquire_lock,
    _claim_pending_request,
    _execute_job,
    _job_is_due,
    _next_due_job,
    _refresh_lock,
    run_job_once,
    run_metadata_sync,
)
from openpaper.settings import get_system_settings, request_job, update_system_settings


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


def test_scheduler_poll_does_not_migrate_or_scan_papers(tmp_path: Path) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    original_connect = sqlite3.connect
    statements: list[str] = []

    def read_only_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.execute("PRAGMA query_only = ON")
        connection.set_trace_callback(statements.append)
        return connection

    with patch("sqlite3.connect", side_effect=read_only_connect):
        _next_due_job(database, CONFIG_PATH)

    assert statements
    assert not any("FROM papers" in sql for sql in statements)
    assert not any("CREATE " in sql or "DROP " in sql for sql in statements)


def test_refreshed_lock_excludes_competitor_after_long_job(tmp_path: Path) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    assert _acquire_lock(database, "long-job")
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            "UPDATE scheduler_lock SET heartbeat_at = ?",
            ((datetime.now(timezone.utc) - timedelta(hours=7)).isoformat(),),
        )
    connection.close()

    assert not _refresh_lock(database, "wrong-owner")
    assert _refresh_lock(database, "long-job")
    assert not _acquire_lock(database, "competitor")


def test_job_heartbeats_while_running_and_releases_lock(tmp_path: Path) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    refreshed = threading.Event()

    def refresh(*args):
        result = _refresh_lock(*args)
        if result:
            refreshed.set()
        return result

    def job(*args, **kwargs):
        assert refreshed.wait(5), "heartbeat did not run during the job"
        assert not _acquire_lock(database, "competitor")
        return {}

    with (
        patch("openpaper.scheduler.LOCK_HEARTBEAT_SECONDS", 0.01),
        patch("openpaper.scheduler._refresh_lock", side_effect=refresh),
        patch("openpaper.scheduler.run_metadata_sync", side_effect=job),
    ):
        result = run_job_once(
            database, CONFIG_PATH, job_type="metadata_sync", data_directory=tmp_path
        )

    assert result["status"] == "completed"
    connection = sqlite3.connect(database)
    assert connection.execute("SELECT * FROM scheduler_lock").fetchall() == []
    connection.close()
    assert not any(t.name == "openpaper-lock-heartbeat" for t in threading.enumerate())


def test_job_start_failure_releases_lock_and_restores_request(tmp_path: Path) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    request_job(database, "metadata_sync")
    request = _claim_pending_request(database)
    assert request is not None
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TRIGGER reject_job BEFORE INSERT ON job_runs "
        "BEGIN SELECT RAISE(ABORT, 'cannot start job'); END;"
    )
    connection.close()

    with pytest.raises(sqlite3.IntegrityError, match="cannot start job"):
        _execute_job(
            database, CONFIG_PATH, job_type="metadata_sync", trigger_type="manual",
            env_path=tmp_path / ".env", data_directory=tmp_path,
            owner="test-worker", request_id=request["request_id"],
        )

    connection = sqlite3.connect(database)
    assert connection.execute("SELECT * FROM scheduler_lock").fetchall() == []
    assert connection.execute("SELECT status FROM job_requests").fetchone()[0] == "pending"
    connection.close()
    assert not any(t.name == "openpaper-lock-heartbeat" for t in threading.enumerate())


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
@patch("openpaper.scheduler.fetch_year")
def test_metadata_sync_reports_blocked_source_as_partial(
    fetch_year_mock,
    prepublication_mock,
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    _configure_years(database, 2026, 2026)
    fetch_year_mock.return_value = []
    blocked = {
        "url": "https://example.test/program",
        "error": "source returned an anti-bot challenge",
        "kind": "blocked",
    }
    prepublication_mock.return_value = {
        "runs": [
            {
                "venue": "ASPLOS",
                "source": "asplos_program",
                "inserted_keys": [],
                "errors": [blocked],
            }
        ],
        "fetched": 0,
        "inserted": 0,
        "updated": 0,
        "errors": [blocked],
    }

    result = run_metadata_sync(
        database,
        CONFIG_PATH,
        data_directory=tmp_path,
    )

    assert result["partial"] is True
    assert result["errors"] == [
        {
            "year": 2026,
            "stage": "prepublication",
            "venue": "ASPLOS",
            "source": "asplos_program",
            "url": "https://example.test/program",
            "message": "source returned an anti-bot challenge",
            "kind": "blocked",
        }
    ]
    assert result["warnings"] == result["errors"]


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
