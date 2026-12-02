from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpaper.affiliations import enrich_affiliations
from openpaper.dblp import (
    DblpError,
    fetch_year,
    fetch_year_authors,
    upsert_authors,
    upsert_sqlite,
)
from openpaper.recovery import recover_missing_abstracts
from openpaper.publications import sync_prepublication_sources
from openpaper.search import ensure_search_schema
from openpaper.settings import (
    JOB_TYPES,
    SettingsError,
    ensure_system_schema,
    get_active_sources,
    get_runtime_settings,
    get_system_settings,
    request_job,
)


class SchedulerError(RuntimeError):
    """Raised when an automated OpenPaper job cannot run safely."""


LOCK_HEARTBEAT_SECONDS = 60


class MetadataSyncError(SchedulerError):
    """Raised when every applicable metadata source failed."""

    def __init__(self, message: str, summary: dict[str, Any]) -> None:
        super().__init__(message)
        self.summary = summary


def run_worker(
    database_path: Path,
    config_path: Path,
    *,
    env_path: Path = Path(".env"),
    data_directory: Path = Path("data"),
    poll_seconds: int = 30,
    once: bool = False,
) -> None:
    if poll_seconds < 1:
        raise SchedulerError("poll_seconds must be positive")
    ensure_system_schema(database_path, config_path)
    _load_secret_files()
    owner = f"{os.getpid()}-{uuid.uuid4()}"
    while True:
        request = _claim_pending_request(database_path)
        if request is not None:
            try:
                _execute_job(
                    database_path,
                    config_path,
                    job_type=request["job_type"],
                    trigger_type="manual",
                    env_path=env_path,
                    data_directory=data_directory,
                    owner=owner,
                    request_id=request["request_id"],
                )
            except SchedulerError as exc:
                if "another OpenPaper update job" in str(exc):
                    _reset_claim(database_path, request["request_id"])
                print(f"worker job error: {exc}", file=sys.stderr, flush=True)
            except Exception as exc:
                print(f"worker job error: {exc}", file=sys.stderr, flush=True)
        else:
            job_type = _next_due_job(database_path, config_path)
            if job_type is not None:
                try:
                    _execute_job(
                        database_path,
                        config_path,
                        job_type=job_type,
                        trigger_type="scheduled",
                        env_path=env_path,
                        data_directory=data_directory,
                        owner=owner,
                    )
                except Exception as exc:
                    print(
                        f"worker job error: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
        if once:
            return
        time.sleep(poll_seconds)


def run_job_once(
    database_path: Path,
    config_path: Path,
    *,
    job_type: str,
    env_path: Path = Path(".env"),
    data_directory: Path = Path("data"),
) -> dict[str, Any]:
    ensure_system_schema(database_path, config_path)
    _load_secret_files()
    return _execute_job(
        database_path,
        config_path,
        job_type=job_type,
        trigger_type="cli",
        env_path=env_path,
        data_directory=data_directory,
        owner=f"{os.getpid()}-{uuid.uuid4()}",
    )


def run_metadata_sync(
    database_path: Path,
    config_path: Path,
    *,
    data_directory: Path,
) -> dict[str, Any]:
    settings_payload = get_system_settings(database_path, config_path)
    settings = settings_payload["settings"]
    sources = get_active_sources(database_path, config_path)
    if not sources:
        raise SchedulerError("no publication sources are enabled")
    years = _metadata_years(
        database_path,
        sources=[source.acronym for source in sources],
        from_year=settings["data_start_year"],
        to_year=settings["effective_end_year"],
    )
    backup = backup_database(
        database_path,
        data_directory / "backups",
    )
    total_fetched = 0
    total_prepublication_fetched = 0
    new_keys: list[str] = []
    updated_by_year: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    successful_stages = 0
    for year in years:
        records: list[dict[str, Any]] = []
        upsert_report: dict[str, Any] = {
            "inserted_keys": [],
            "reconciled": [],
        }
        year_new_keys: list[str] = []
        dblp_stage: dict[str, Any] = {
            "status": "failed",
            "fetched": 0,
            "new": 0,
            "reconciled": 0,
        }
        authors_stage: dict[str, Any] = {
            "status": "skipped",
            "reason": "dblp_failed",
        }
        try:
            records = fetch_year(sources, year)
        except DblpError as exc:
            errors.append(
                {
                    "year": year,
                    "stage": "dblp",
                    "source": "DBLP",
                    "message": str(exc),
                }
            )
        else:
            upsert_report = upsert_sqlite(database_path, records)
            year_new_keys = list(upsert_report["inserted_keys"])
            reconciled = list(upsert_report["reconciled"])
            dblp_stage = {
                "status": "completed",
                "fetched": len(records),
                "new": len(year_new_keys),
                "reconciled": len(reconciled),
            }
            successful_stages += 1
            author_keys = {
                *year_new_keys,
                *(item["dblp_key"] for item in reconciled),
            }
            if not author_keys:
                authors_stage = {
                    "status": "skipped",
                    "reason": "no_new_papers",
                }
            else:
                try:
                    authors = fetch_year_authors(sources, year)
                except DblpError as exc:
                    authors_stage = {
                        "status": "failed",
                        "fetched": 0,
                    }
                    errors.append(
                        {
                            "year": year,
                            "stage": "authors",
                            "source": "DBLP",
                            "message": str(exc),
                        }
                    )
                else:
                    filtered_authors = {
                        key: value
                        for key, value in authors.items()
                        if key in author_keys
                    }
                    upsert_authors(database_path, filtered_authors)
                    authors_stage = {
                        "status": "completed",
                        "fetched": len(filtered_authors),
                    }
        prepublication = sync_prepublication_sources(
            database_path,
            config_path,
            year=year,
            venues=sources,
        )
        prepublication_status = _prepublication_stage_status(
            prepublication
        )
        if prepublication_status in {"completed", "partial"}:
            successful_stages += 1
        for report in prepublication["runs"]:
            for source_error in report.get("errors", []):
                entry = {
                    "year": year,
                    "stage": "prepublication",
                    "venue": report.get("venue"),
                    "source": report.get("source"),
                    "url": source_error.get("url"),
                    "message": source_error.get(
                        "error",
                        str(source_error),
                    ),
                }
                kind = source_error.get("kind")
                if kind == "not_available":
                    continue
                if kind:
                    entry["kind"] = kind
                errors.append(entry)
                if kind == "blocked":
                    warnings.append(entry)
        prepublication_keys = [
            key
            for report in prepublication["runs"]
            for key in report["inserted_keys"]
        ]
        total_fetched += len(records)
        total_prepublication_fetched += prepublication["fetched"]
        new_keys.extend(year_new_keys)
        new_keys.extend(prepublication_keys)
        updated_by_year[str(year)] = {
            "fetched": len(records),
            "new": len(year_new_keys) + prepublication["inserted"],
            "dblp_new": len(year_new_keys),
            "dblp_reconciled": len(upsert_report["reconciled"]),
            "prepublication_fetched": prepublication["fetched"],
            "prepublication_new": prepublication["inserted"],
            "prepublication_updated": prepublication["updated"],
            "prepublication_errors": len(prepublication["errors"]),
            "dblp": dblp_stage,
            "authors": authors_stage,
            "prepublication": {
                "status": prepublication_status,
                "fetched": prepublication["fetched"],
                "new": prepublication["inserted"],
                "updated": prepublication["updated"],
                "errors": len(prepublication["errors"]),
            },
        }
    search_report = ensure_search_schema(database_path)
    abstract_request = None
    if new_keys and settings["auto_abstracts"]:
        abstract_request = request_job(database_path, "abstract_retry")
    summary = {
        "years": years,
        "sources": [source.acronym for source in sources],
        "fetched": total_fetched,
        "prepublication_fetched": total_prepublication_fetched,
        "new_papers": len(new_keys),
        "new_keys": new_keys,
        "by_year": updated_by_year,
        "search_index": search_report,
        "backup": backup.as_posix(),
        "abstract_request": abstract_request,
        "partial": bool(errors) and successful_stages > 0,
        "errors": errors,
        "warnings": warnings,
    }
    if errors and successful_stages == 0:
        raise MetadataSyncError(
            "all applicable metadata sources failed",
            summary,
        )
    return summary


def _prepublication_stage_status(report: dict[str, Any]) -> str:
    runs = list(report.get("runs", []))
    if not runs:
        return "skipped"
    if not report.get("errors"):
        return "completed"
    has_success = bool(report.get("fetched")) or any(
        not run.get("errors") for run in runs
    )
    return "partial" if has_success else "failed"


def run_abstract_retry(
    database_path: Path,
    config_path: Path,
    *,
    env_path: Path,
    data_directory: Path,
) -> dict[str, Any]:
    settings = get_system_settings(
        database_path,
        config_path,
    )["settings"]
    return recover_missing_abstracts(
        database_path,
        from_year=settings["data_start_year"],
        to_year=settings["effective_end_year"],
        min_retry_days=settings["abstract_retry_days"],
        env_path=env_path,
        report_path=(
            data_directory
            / "papers"
            / "missing_abstract_retry.summary.json"
        ),
    )


def run_affiliation_sync(
    database_path: Path,
    config_path: Path,
    *,
    env_path: Path,
    data_directory: Path,
) -> dict[str, Any]:
    settings = get_system_settings(
        database_path,
        config_path,
    )["settings"]
    return enrich_affiliations(
        database_path,
        from_year=settings["data_start_year"],
        to_year=settings["effective_end_year"],
        env_path=env_path,
        workers=4,
        report_path=(
            data_directory
            / "papers"
            / "affiliations.summary.json"
        ),
    )


def backup_database(
    database_path: Path,
    backup_directory: Path,
    *,
    keep: int = 7,
) -> Path:
    if keep < 1:
        raise SchedulerError("at least one database backup must be kept")
    backup_directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = backup_directory / f"openpaper-{timestamp}.sqlite3"
    source = sqlite3.connect(database_path, timeout=30)
    target = sqlite3.connect(destination)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    backups = sorted(
        backup_directory.glob("openpaper-*.sqlite3"),
        key=lambda path: path.name,
        reverse=True,
    )
    for expired in backups[keep:]:
        expired.unlink(missing_ok=True)
    return destination


def _execute_job(
    database_path: Path,
    config_path: Path,
    *,
    job_type: str,
    trigger_type: str,
    env_path: Path,
    data_directory: Path,
    owner: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    if job_type not in JOB_TYPES:
        raise SchedulerError(f"unsupported job type: {job_type}")
    if not _acquire_lock(database_path, owner):
        raise SchedulerError("another OpenPaper update job is running")
    run_id = str(uuid.uuid4())
    started_at = _now()
    heartbeat_stop = threading.Event()
    heartbeat_thread = threading.Thread(
        target=_maintain_lock,
        args=(database_path, owner, heartbeat_stop),
        name="openpaper-lock-heartbeat",
        daemon=True,
    )
    heartbeat_started = False
    run_created = False
    try:
        heartbeat_thread.start()
        heartbeat_started = True
        connection = sqlite3.connect(database_path, timeout=30)
        try:
            with connection:
                connection.execute(
                    """
                    INSERT INTO job_runs (
                        run_id, job_type, trigger_type, status, started_at
                    ) VALUES (?, ?, ?, 'running', ?)
                    """,
                    (run_id, job_type, trigger_type, started_at),
                )
                if request_id:
                    connection.execute(
                        """
                        UPDATE job_requests
                        SET status = 'running', started_at = ?, run_id = ?
                        WHERE request_id = ?
                        """,
                        (started_at, run_id, request_id),
                    )
            run_created = True
        finally:
            connection.close()
        if job_type == "metadata_sync":
            summary = run_metadata_sync(
                database_path,
                config_path,
                data_directory=data_directory,
            )
        elif job_type == "abstract_retry":
            summary = run_abstract_retry(
                database_path,
                config_path,
                env_path=env_path,
                data_directory=data_directory,
            )
        else:
            summary = run_affiliation_sync(
                database_path,
                config_path,
                env_path=env_path,
                data_directory=data_directory,
            )
        terminal_status = (
            "partial"
            if job_type == "metadata_sync"
            and summary.get("partial") is True
            else "completed"
        )
        _finish_job(
            database_path,
            run_id=run_id,
            request_id=request_id,
            status=terminal_status,
            summary=summary,
        )
        return {
            "run_id": run_id,
            "job_type": job_type,
            "status": terminal_status,
            "summary": summary,
        }
    except Exception as exc:
        failure_summary = (
            exc.summary if isinstance(exc, MetadataSyncError) else None
        )
        if run_created:
            _finish_job(
                database_path,
                run_id=run_id,
                request_id=request_id,
                status="failed",
                summary=failure_summary,
                error=str(exc),
            )
        elif request_id:
            _reset_claim(database_path, request_id)
        raise
    finally:
        heartbeat_stop.set()
        if heartbeat_started:
            heartbeat_thread.join()
        _release_lock(database_path, owner)


def _next_due_job(
    database_path: Path,
    config_path: Path,
) -> str | None:
    settings = get_runtime_settings(database_path)
    try:
        local_now = datetime.now(ZoneInfo(settings["timezone"]))
    except ZoneInfoNotFoundError as exc:
        raise SettingsError(
            f"unknown timezone: {settings['timezone']}"
        ) from exc
    jobs = (
        (
            "metadata_sync",
            settings["auto_metadata"],
            settings["metadata_interval_hours"],
        ),
        (
            "abstract_retry",
            settings["auto_abstracts"],
            settings["abstract_interval_hours"],
        ),
        (
            "affiliation_sync",
            settings["auto_affiliations"],
            settings["affiliation_interval_hours"],
        ),
    )
    for job_type, enabled, interval_hours in jobs:
        if enabled and _job_is_due(
            database_path,
            job_type=job_type,
            interval_hours=interval_hours,
            local_now=local_now,
            update_hour=settings["update_hour"],
        ):
            return job_type
    return None


def _job_is_due(
    database_path: Path,
    *,
    job_type: str,
    interval_hours: int,
    local_now: datetime,
    update_hour: int,
) -> bool:
    connection = sqlite3.connect(database_path)
    try:
        row = connection.execute(
            """
            SELECT completed_at, status
            FROM job_runs
            WHERE job_type = ?
              AND trigger_type = 'scheduled'
              AND completed_at IS NOT NULL
            ORDER BY completed_at DESC
            LIMIT 1
            """,
            (job_type,),
        ).fetchone()
    finally:
        connection.close()

    anchor = local_now.replace(
        hour=update_hour,
        minute=0,
        second=0,
        microsecond=0,
    )
    if local_now < anchor:
        return False
    if row is None:
        return True
    last_run = datetime.fromisoformat(row[0])
    now_utc = local_now.astimezone(timezone.utc)
    last_local = last_run.astimezone(local_now.tzinfo)
    if interval_hours >= 24:
        if last_local.date() > local_now.date():
            return False
        if last_local.date() < local_now.date():
            return True
        if last_local < anchor:
            return True
        if row[1] != "failed":
            return False
        return now_utc - last_run >= timedelta(hours=6)
    effective_interval = (
        min(interval_hours, 6)
        if row[1] == "failed"
        else interval_hours
    )
    return now_utc - last_run >= timedelta(
        hours=effective_interval
    )


def _metadata_years(
    database_path: Path,
    *,
    sources: list[str],
    from_year: int,
    to_year: int,
) -> list[int]:
    years = {
        year
        for year in (to_year - 1, to_year)
        if from_year <= year <= to_year
    }
    connection = sqlite3.connect(database_path)
    try:
        for year in range(from_year, to_year + 1):
            for source in sources:
                exists = connection.execute(
                    """
                    SELECT 1
                    FROM papers
                    WHERE venue = ? AND year = ?
                      AND dblp_record_key IS NOT NULL
                    LIMIT 1
                    """,
                    (source, year),
                ).fetchone()
                if exists is None:
                    years.add(year)
                    break
    finally:
        connection.close()
    return sorted(years)


def _claim_pending_request(
    database_path: Path,
) -> dict[str, str] | None:
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT request_id, job_type
            FROM job_requests
            WHERE status = 'pending'
            ORDER BY requested_at
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            connection.commit()
            return None
        connection.execute(
            """
            UPDATE job_requests
            SET status = 'claimed'
            WHERE request_id = ? AND status = 'pending'
            """,
            (row["request_id"],),
        )
        connection.commit()
        return dict(row)
    finally:
        connection.close()


def _reset_claim(database_path: Path, request_id: str) -> None:
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        with connection:
            connection.execute(
                """
                UPDATE job_requests
                SET status = 'pending'
                WHERE request_id = ? AND status = 'claimed'
                """,
                (request_id,),
            )
    finally:
        connection.close()


def _acquire_lock(database_path: Path, owner: str) -> bool:
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT owner, heartbeat_at FROM scheduler_lock WHERE lock_id = 1"
        ).fetchone()
        if row is not None:
            heartbeat = datetime.fromisoformat(row[1])
            if datetime.now(timezone.utc) - heartbeat < timedelta(hours=6):
                connection.rollback()
                return False
            connection.execute(
                "DELETE FROM scheduler_lock WHERE lock_id = 1"
            )
        now = _now()
        connection.execute(
            """
            INSERT INTO scheduler_lock (
                lock_id, owner, acquired_at, heartbeat_at
            ) VALUES (1, ?, ?, ?)
            """,
            (owner, now, now),
        )
        connection.commit()
        return True
    finally:
        connection.close()


def _refresh_lock(database_path: Path, owner: str) -> bool:
    connection = sqlite3.connect(database_path, timeout=5)
    try:
        with connection:
            cursor = connection.execute(
                "UPDATE scheduler_lock SET heartbeat_at = ? "
                "WHERE lock_id = 1 AND owner = ?",
                (_now(), owner),
            )
        return cursor.rowcount == 1
    finally:
        connection.close()


def _maintain_lock(
    database_path: Path, owner: str, stop: threading.Event
) -> None:
    while not stop.wait(LOCK_HEARTBEAT_SECONDS):
        try:
            if not _refresh_lock(database_path, owner):
                print("worker lost scheduler lock ownership", file=sys.stderr, flush=True)
                return
        except sqlite3.Error as exc:
            # A transient busy database must not stop future heartbeats.
            print(f"worker lock heartbeat error: {exc}", file=sys.stderr, flush=True)


def _release_lock(database_path: Path, owner: str) -> None:
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        with connection:
            connection.execute(
                "DELETE FROM scheduler_lock WHERE lock_id = 1 AND owner = ?",
                (owner,),
            )
    finally:
        connection.close()


def _finish_job(
    database_path: Path,
    *,
    run_id: str,
    request_id: str | None,
    status: str,
    summary: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    completed_at = _now()
    serialized = (
        json.dumps(summary, ensure_ascii=False)
        if summary is not None
        else None
    )
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        with connection:
            connection.execute(
                """
                UPDATE job_runs
                SET status = ?, completed_at = ?,
                    summary_json = ?, error = ?
                WHERE run_id = ?
                """,
                (status, completed_at, serialized, error, run_id),
            )
            if request_id:
                connection.execute(
                    """
                    UPDATE job_requests
                    SET status = ?, completed_at = ?, error = ?
                    WHERE request_id = ?
                    """,
                    (status, completed_at, error, request_id),
                )
    finally:
        connection.close()


def _load_secret_files() -> None:
    for name in ("S2_API_KEY", "OPENALEX_API_KEY"):
        path_value = os.environ.get(f"{name}_FILE", "").strip()
        if path_value and not os.environ.get(name):
            os.environ[name] = Path(path_value).read_text(
                encoding="utf-8"
            ).strip()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
