from __future__ import annotations

import json
import math
import sqlite3
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpaper.venues import (
    Venue,
    canonicalize_venue_acronym,
    load_venue_config,
)
from openpaper.activity import ensure_activity_schema
from openpaper.favorites import ensure_favorite_schema
from openpaper.publications import ensure_publication_schema


class SettingsError(RuntimeError):
    """Raised when persisted application settings are invalid."""


JOB_TYPES = frozenset(
    {"metadata_sync", "abstract_retry", "affiliation_sync"}
)


def ensure_system_schema(
    database_path: Path,
    config_path: Path,
) -> None:
    if not database_path.exists():
        raise SettingsError(f"database does not exist: {database_path}")
    _, sources = load_venue_config(config_path)
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        with connection:
            ensure_publication_schema(connection)
            ensure_activity_schema(connection)
            ensure_favorite_schema(connection)
            paper_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(papers)")
            }
            if "publication_type" not in paper_columns:
                connection.execute(
                    """
                    ALTER TABLE papers
                    ADD COLUMN publication_type TEXT NOT NULL
                    DEFAULT 'conference'
                    """
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS system_settings (
                    settings_id INTEGER PRIMARY KEY CHECK (settings_id = 1),
                    data_start_year INTEGER NOT NULL,
                    data_end_mode TEXT NOT NULL
                        CHECK (data_end_mode IN ('current', 'fixed')),
                    data_end_year INTEGER,
                    recommendation_year_bias REAL NOT NULL DEFAULT 0.5,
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

                CREATE TABLE IF NOT EXISTS source_settings (
                    source_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    recommendation_weight REAL NOT NULL DEFAULT 1.0,
                    publication_type TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS job_runs (
                    run_id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    summary_json TEXT,
                    error TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_job_runs_type_started
                    ON job_runs (job_type, started_at DESC);

                CREATE TABLE IF NOT EXISTS job_requests (
                    request_id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    requested_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    run_id TEXT,
                    error TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_job_requests_status
                    ON job_requests (status, requested_at);

                CREATE TABLE IF NOT EXISTS scheduler_lock (
                    lock_id INTEGER PRIMARY KEY CHECK (lock_id = 1),
                    owner TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL
                );
                """
            )
            system_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(system_settings)"
                )
            }
            if "recommendation_year_bias" not in system_columns:
                connection.execute(
                    """
                    ALTER TABLE system_settings
                    ADD COLUMN recommendation_year_bias REAL NOT NULL
                    DEFAULT 0.5
                    """
                )
            source_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(source_settings)"
                )
            }
            if "recommendation_weight" not in source_columns:
                connection.execute(
                    """
                    ALTER TABLE source_settings
                    ADD COLUMN recommendation_weight REAL NOT NULL
                    DEFAULT 1.0
                    """
                )
            now = _now()
            connection.execute(
                """
                INSERT OR IGNORE INTO system_settings (
                    settings_id,
                    data_start_year,
                    data_end_mode,
                    data_end_year,
                    updated_at
                ) VALUES (1, 2020, 'current', NULL, ?)
                """,
                (now,),
            )
            connection.executemany(
                """
                INSERT INTO source_settings (
                    source_id, enabled, publication_type, updated_at
                ) VALUES (?, 1, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    publication_type = excluded.publication_type
                """,
                [
                    (
                        source.acronym,
                        source.publication_type,
                        now,
                    )
                    for source in sources
                ],
            )
    finally:
        connection.close()


def get_system_settings(
    database_path: Path,
    config_path: Path,
    *,
    initialize: bool = True,
) -> dict[str, Any]:
    # Standalone callers may need migrations; the running web app already
    # initializes once at startup and must keep GET requests read-only.
    if initialize:
        ensure_system_schema(database_path, config_path)
    _, catalog = load_venue_config(config_path)
    connection = sqlite3.connect(
        f"{database_path.resolve().as_uri()}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT * FROM system_settings WHERE settings_id = 1"
        ).fetchone()
        if row is None:
            raise SettingsError("system settings are missing")
        selections = {
            item["source_id"]: item
            for item in connection.execute(
                """
                SELECT source_id, enabled, recommendation_weight
                FROM source_settings
                """
            )
        }
        counts = {
            item["venue"]: int(item["paper_count"])
            for item in connection.execute(
                """
                SELECT venue, COUNT(*) AS paper_count
                FROM papers
                WHERE is_in_scope = 1
                GROUP BY venue
                """
            )
        }
        return {
            "settings": _serialize_settings(row),
            "sources": [
                _serialize_source(
                    source,
                    enabled=(
                        bool(selections[source.acronym]["enabled"])
                        if source.acronym in selections
                        else True
                    ),
                    recommendation_weight=(
                        selections[source.acronym][
                            "recommendation_weight"
                        ]
                        if source.acronym in selections
                        else 1.0
                    ),
                    paper_count=counts.get(source.acronym, 0),
                )
                for source in catalog
            ],
        }
    finally:
        connection.close()


def get_runtime_settings(database_path: Path) -> dict[str, Any]:
    """Read initialized settings without migrations or paper-count scans."""
    connection = sqlite3.connect(
        f"{database_path.resolve().as_uri()}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT * FROM system_settings WHERE settings_id = 1"
        ).fetchone()
        if row is None:
            raise SettingsError("system settings are missing")
        return _serialize_settings(row)
    finally:
        connection.close()


def update_system_settings(
    database_path: Path,
    config_path: Path,
    payload: dict[str, Any],
) -> dict[str, Any]:
    current = get_system_settings(database_path, config_path)
    existing = current["settings"]
    revision = payload.get("revision")
    if revision is not None and revision != existing["revision"]:
        raise SettingsError(
            "settings were changed by another request; reload and retry"
        )

    values = {
        "data_start_year": payload.get(
            "data_start_year",
            existing["data_start_year"],
        ),
        "data_end_mode": payload.get(
            "data_end_mode",
            existing["data_end_mode"],
        ),
        "data_end_year": payload.get(
            "data_end_year",
            existing["data_end_year"],
        ),
        "auto_metadata": payload.get(
            "auto_metadata",
            existing["auto_metadata"],
        ),
        "metadata_interval_hours": payload.get(
            "metadata_interval_hours",
            existing["metadata_interval_hours"],
        ),
        "auto_abstracts": payload.get(
            "auto_abstracts",
            existing["auto_abstracts"],
        ),
        "abstract_retry_days": payload.get(
            "abstract_retry_days",
            existing["abstract_retry_days"],
        ),
        "abstract_interval_hours": payload.get(
            "abstract_interval_hours",
            existing["abstract_interval_hours"],
        ),
        "auto_affiliations": payload.get(
            "auto_affiliations",
            existing["auto_affiliations"],
        ),
        "affiliation_interval_hours": payload.get(
            "affiliation_interval_hours",
            existing["affiliation_interval_hours"],
        ),
        "update_hour": payload.get(
            "update_hour",
            existing["update_hour"],
        ),
        "timezone": payload.get("timezone", existing["timezone"]),
        "recommendation_year_bias": payload.get(
            "recommendation_year_bias",
            existing["recommendation_year_bias"],
        ),
    }
    _validate_settings(values)
    values["recommendation_year_bias"] = _validate_preference_value(
        values["recommendation_year_bias"],
        field="recommendation_year_bias",
    )
    enabled_sources = payload.get("enabled_sources")
    catalog_ids = tuple(source["id"] for source in current["sources"])
    if enabled_sources is not None:
        if not isinstance(enabled_sources, list):
            raise SettingsError("enabled_sources must be an array")
        selected_ids: set[str] = set()
        unknown: list[str] = []
        for source_id in enabled_sources:
            raw_source_id = str(source_id).strip()
            if not raw_source_id:
                continue
            canonical_id = canonicalize_venue_acronym(
                raw_source_id,
                catalog_ids,
            )
            if canonical_id is None:
                unknown.append(raw_source_id)
            else:
                selected_ids.add(canonical_id)
        unknown = sorted(set(unknown), key=str.casefold)
        if unknown:
            raise SettingsError(
                f"unknown sources: {', '.join(unknown)}"
            )
        if not selected_ids:
            raise SettingsError("at least one source must remain enabled")
    else:
        selected_ids = {
            source["id"]
            for source in current["sources"]
            if source["enabled"]
        }

    if "recommendation_weights" not in payload:
        recommendation_weights = {
            source["id"]: source["recommendation_weight"]
            for source in current["sources"]
        }
    else:
        raw_weights = payload["recommendation_weights"]
        if not isinstance(raw_weights, dict):
            raise SettingsError("recommendation_weights must be an object")
        recommendation_weights: dict[str, float] = {}
        unknown: list[str] = []
        for source_id, weight in raw_weights.items():
            raw_source_id = str(source_id).strip()
            canonical_id = canonicalize_venue_acronym(
                raw_source_id,
                catalog_ids,
            )
            if canonical_id is None:
                unknown.append(raw_source_id)
                continue
            if canonical_id in recommendation_weights:
                raise SettingsError(
                    f"duplicate source in recommendation_weights: "
                    f"{canonical_id}"
                )
            recommendation_weights[canonical_id] = (
                _validate_preference_value(
                    weight,
                    field=f"recommendation weight for {canonical_id}",
                )
            )
        if unknown:
            raise SettingsError(
                "unknown recommendation sources: "
                + ", ".join(sorted(set(unknown), key=str.casefold))
            )
        if set(recommendation_weights) != set(catalog_ids):
            raise SettingsError(
                "recommendation_weights must include every configured "
                "source exactly once"
            )
    if not any(
        recommendation_weights[source_id] > 0
        for source_id in selected_ids
    ):
        raise SettingsError(
            "at least one enabled source must have a recommendation "
            "weight above 0"
        )

    connection = sqlite3.connect(database_path, timeout=30)
    try:
        with connection:
            cursor = connection.execute(
                """
                UPDATE system_settings
                SET data_start_year = ?,
                    data_end_mode = ?,
                    data_end_year = ?,
                    recommendation_year_bias = ?,
                    auto_metadata = ?,
                    metadata_interval_hours = ?,
                    auto_abstracts = ?,
                    abstract_retry_days = ?,
                    abstract_interval_hours = ?,
                    auto_affiliations = ?,
                    affiliation_interval_hours = ?,
                    update_hour = ?,
                    timezone = ?,
                    revision = revision + 1,
                    updated_at = ?
                WHERE settings_id = 1 AND revision = ?
                """,
                (
                    values["data_start_year"],
                    values["data_end_mode"],
                    (
                        values["data_end_year"]
                        if values["data_end_mode"] == "fixed"
                        else None
                    ),
                    values["recommendation_year_bias"],
                    int(bool(values["auto_metadata"])),
                    values["metadata_interval_hours"],
                    int(bool(values["auto_abstracts"])),
                    values["abstract_retry_days"],
                    values["abstract_interval_hours"],
                    int(bool(values["auto_affiliations"])),
                    values["affiliation_interval_hours"],
                    values["update_hour"],
                    values["timezone"],
                    _now(),
                    existing["revision"],
                ),
            )
            if cursor.rowcount != 1:
                raise SettingsError(
                    "settings were changed by another request; reload and retry"
                )
            connection.executemany(
                """
                UPDATE source_settings
                SET enabled = ?, recommendation_weight = ?, updated_at = ?
                WHERE source_id = ?
                """,
                [
                    (
                        int(source_id in selected_ids),
                        recommendation_weights[source_id],
                        _now(),
                        source_id,
                    )
                    for source_id in catalog_ids
                ],
            )
    finally:
        connection.close()
    return get_system_settings(database_path, config_path)


def get_active_sources(
    database_path: Path,
    config_path: Path,
) -> list[Venue]:
    settings = get_system_settings(database_path, config_path)
    enabled = {
        source["id"]
        for source in settings["sources"]
        if source["enabled"]
    }
    _, catalog = load_venue_config(config_path)
    return [source for source in catalog if source.acronym in enabled]


def get_effective_year_range(
    database_path: Path,
    config_path: Path,
) -> tuple[int, int]:
    value = get_system_settings(database_path, config_path)["settings"]
    return value["data_start_year"], value["effective_end_year"]


def request_job(database_path: Path, job_type: str) -> dict[str, str]:
    if job_type not in JOB_TYPES:
        raise SettingsError(f"unsupported job type: {job_type}")
    request_id = str(uuid.uuid4())
    requested_at = _now()
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        with connection:
            existing = connection.execute(
                """
                SELECT request_id
                FROM job_requests
                WHERE job_type = ?
                  AND status IN ('pending', 'claimed', 'running')
                ORDER BY requested_at
                LIMIT 1
                """,
                (job_type,),
            ).fetchone()
            if existing is not None:
                return {
                    "request_id": str(existing[0]),
                    "job_type": job_type,
                    "status": "already_queued",
                }
            connection.execute(
                """
                INSERT INTO job_requests (
                    request_id, job_type, status, requested_at
                ) VALUES (?, ?, 'pending', ?)
                """,
                (request_id, job_type, requested_at),
            )
    finally:
        connection.close()
    return {
        "request_id": request_id,
        "job_type": job_type,
        "status": "pending",
    }


def get_job_status(
    database_path: Path,
    *,
    limit: int = 20,
) -> dict[str, Any]:
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        runs = [
            {
                **dict(row),
                "summary": _parse_json(row["summary_json"]),
            }
            for row in connection.execute(
                """
                SELECT run_id, job_type, trigger_type, status,
                       started_at, completed_at, summary_json, error
                FROM job_runs
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (limit,),
            )
        ]
        for run in runs:
            run.pop("summary_json", None)
        pending = [
            dict(row)
            for row in connection.execute(
                """
                SELECT request_id, job_type, status, requested_at,
                       started_at, completed_at, run_id, error
                FROM job_requests
                WHERE status IN ('pending', 'claimed', 'running')
                ORDER BY requested_at
                """
            )
        ]
        return {"runs": runs, "pending": pending}
    finally:
        connection.close()


def get_daily_update_digest(
    database_path: Path,
    config_path: Path,
    *,
    now: datetime | None = None,
    initialize: bool = True,
) -> dict[str, Any]:
    """Summarize today's latest update outcome for the daily UI reminder."""
    if initialize:
        ensure_system_schema(database_path, config_path)
    settings = get_runtime_settings(database_path)
    timezone_name = settings["timezone"]
    try:
        local_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise SettingsError(
            f"unknown timezone: {timezone_name}"
        ) from exc

    generated_at = now or datetime.now(timezone.utc)
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=timezone.utc)
    local_date = generated_at.astimezone(local_timezone).date()
    definitions = (
        ("metadata_sync", "检查新论文"),
        ("abstract_retry", "重试缺失摘要"),
        ("affiliation_sync", "补全作者机构"),
    )

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        items = [
            _daily_digest_item(
                connection,
                job_type=job_type,
                label=label,
                local_date=local_date,
                local_timezone=local_timezone,
            )
            for job_type, label in definitions
        ]
    finally:
        connection.close()
    return {
        "date": local_date.isoformat(),
        "timezone": timezone_name,
        "generated_at": generated_at.astimezone(timezone.utc).isoformat(),
        "items": items,
    }


def _daily_digest_item(
    connection: sqlite3.Connection,
    *,
    job_type: str,
    label: str,
    local_date: date,
    local_timezone: ZoneInfo,
) -> dict[str, Any]:
    run = connection.execute(
        """
        SELECT run_id, status, started_at, completed_at,
               summary_json, error
        FROM job_runs
        WHERE job_type = ?
        ORDER BY started_at DESC
        LIMIT 1
        """,
        (job_type,),
    ).fetchone()
    if run is not None and run["status"] == "running":
        return _digest_item(
            job_type,
            label,
            state="running",
            message="正在执行",
            run=run,
        )

    if run is not None:
        activity_at = run["completed_at"] or run["started_at"]
        activity_date = _timestamp_local_date(
            activity_at,
            local_timezone,
        )
        if activity_date == local_date:
            if run["status"] == "failed":
                return _digest_item(
                    job_type,
                    label,
                    state="failed",
                    message="执行失败，可在设置中重试",
                    run=run,
                )
            if run["status"] in {"completed", "partial"}:
                summary = _parse_json(run["summary_json"])
                count, message = _digest_result(job_type, summary)
                blocked_sources = _non_negative_int(
                    len(summary.get("warnings", []))
                    if isinstance(summary, dict)
                    and isinstance(summary.get("warnings"), list)
                    else 0
                )
                if job_type == "metadata_sync" and blocked_sources:
                    message = (
                        f"{message}，{blocked_sources} 个来源被站点验证拦截"
                    )
                if run["status"] == "partial":
                    if job_type == "metadata_sync" and count == 0:
                        message = "未发现新论文"
                    message = f"{message}，部分来源同步失败"
                return _digest_item(
                    job_type,
                    label,
                    state=(
                        "partial"
                        if run["status"] == "partial"
                        else ("new" if count > 0 else "none")
                    ),
                    message=message,
                    run=run,
                    new_count=count,
                    has_new=count > 0,
                )

    request = connection.execute(
        """
        SELECT status, requested_at
        FROM job_requests
        WHERE job_type = ?
          AND status IN ('pending', 'claimed', 'running')
        ORDER BY requested_at DESC
        LIMIT 1
        """,
        (job_type,),
    ).fetchone()
    if request is not None:
        request_date = _timestamp_local_date(
            request["requested_at"],
            local_timezone,
        )
        if request_date == local_date:
            state = (
                "running"
                if request["status"] in {"claimed", "running"}
                else "queued"
            )
            return _digest_item(
                job_type,
                label,
                state=state,
                message="正在执行" if state == "running" else "已排队，等待执行",
            )

    return _digest_item(
        job_type,
        label,
        state="not_run",
        message="今日尚未执行",
    )


def _digest_result(
    job_type: str,
    summary: Any,
) -> tuple[int, str]:
    payload = summary if isinstance(summary, dict) else {}
    if job_type == "metadata_sync":
        count = _non_negative_int(payload.get("new_papers"))
        return (
            count,
            f"发现 {count} 篇新论文" if count else "今日未发现新论文",
        )
    if job_type == "abstract_retry":
        count = _non_negative_int(payload.get("recovered"))
        return (
            count,
            f"补回 {count} 篇缺失摘要" if count else "今日未补回摘要",
        )

    results = payload.get("results")
    result_payload = results if isinstance(results, dict) else {}
    count = _non_negative_int(result_payload.get("found"))
    count += _non_negative_int(result_payload.get("partial"))
    return (
        count,
        f"为 {count} 篇论文补全机构" if count else "今日未补全机构",
    )


def _digest_item(
    job_type: str,
    label: str,
    *,
    state: str,
    message: str,
    run: sqlite3.Row | None = None,
    new_count: int | None = None,
    has_new: bool | None = None,
) -> dict[str, Any]:
    return {
        "job_type": job_type,
        "label": label,
        "state": state,
        "message": message,
        "has_new": has_new,
        "new_count": new_count,
        "run_id": run["run_id"] if run is not None else None,
        "completed_at": (
            run["completed_at"] if run is not None else None
        ),
    }


def _timestamp_local_date(
    value: str | None,
    local_timezone: ZoneInfo,
) -> date | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(local_timezone).date()


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _serialize_settings(row: sqlite3.Row) -> dict[str, Any]:
    end_year = (
        datetime.now().year
        if row["data_end_mode"] == "current"
        else int(row["data_end_year"])
    )
    return {
        "data_start_year": int(row["data_start_year"]),
        "data_end_mode": row["data_end_mode"],
        "data_end_year": row["data_end_year"],
        "effective_end_year": end_year,
        "recommendation_year_bias": _validate_preference_value(
            row["recommendation_year_bias"],
            field="recommendation_year_bias",
        ),
        "auto_metadata": bool(row["auto_metadata"]),
        "metadata_interval_hours": int(row["metadata_interval_hours"]),
        "auto_abstracts": bool(row["auto_abstracts"]),
        "abstract_retry_days": int(row["abstract_retry_days"]),
        "abstract_interval_hours": int(row["abstract_interval_hours"]),
        "auto_affiliations": bool(row["auto_affiliations"]),
        "affiliation_interval_hours": int(
            row["affiliation_interval_hours"]
        ),
        "update_hour": int(row["update_hour"]),
        "timezone": row["timezone"],
        "revision": int(row["revision"]),
        "updated_at": row["updated_at"],
    }


def _serialize_source(
    source: Venue,
    *,
    enabled: bool,
    recommendation_weight: Any,
    paper_count: int,
) -> dict[str, Any]:
    return {
        "id": source.acronym,
        "name": source.name,
        "area": source.area,
        "tier": source.tier,
        "publication_type": source.publication_type,
        "dblp_slug": source.dblp_slug,
        "enabled": enabled,
        "recommendation_weight": _validate_preference_value(
            recommendation_weight,
            field=f"recommendation weight for {source.acronym}",
        ),
        "paper_count": paper_count,
    }


def _validate_preference_value(value: Any, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{field} must be a number")
    normalized = float(value)
    if not math.isfinite(normalized) or not 0.0 <= normalized <= 1.0:
        raise SettingsError(f"{field} must be between 0.0 and 1.0")
    if not math.isclose(
        normalized * 10,
        round(normalized * 10),
        abs_tol=1e-9,
    ):
        raise SettingsError(f"{field} must use increments of 0.1")
    return round(normalized, 1)


def _validate_settings(values: dict[str, Any]) -> None:
    integer_fields = (
        "data_start_year",
        "metadata_interval_hours",
        "abstract_retry_days",
        "abstract_interval_hours",
        "affiliation_interval_hours",
        "update_hour",
    )
    for field in integer_fields:
        if isinstance(values[field], bool) or not isinstance(
            values[field],
            int,
        ):
            raise SettingsError(f"{field} must be an integer")
    if not 1900 <= values["data_start_year"] <= 2200:
        raise SettingsError("data_start_year must be between 1900 and 2200")
    if values["data_end_mode"] not in {"current", "fixed"}:
        raise SettingsError("data_end_mode must be current or fixed")
    if values["data_end_mode"] == "fixed":
        end_year = values["data_end_year"]
        if (
            isinstance(end_year, bool)
            or not isinstance(end_year, int)
            or not 1900 <= end_year <= 2200
        ):
            raise SettingsError(
                "data_end_year must be between 1900 and 2200"
            )
        if end_year < values["data_start_year"]:
            raise SettingsError(
                "data_end_year must not precede data_start_year"
            )
    for field in (
        "metadata_interval_hours",
        "abstract_interval_hours",
        "affiliation_interval_hours",
    ):
        if not 1 <= values[field] <= 24 * 365:
            raise SettingsError(f"{field} must be between 1 and 8760")
    if not 1 <= values["abstract_retry_days"] <= 365:
        raise SettingsError(
            "abstract_retry_days must be between 1 and 365"
        )
    if not 0 <= values["update_hour"] <= 23:
        raise SettingsError("update_hour must be between 0 and 23")
    timezone_name = values["timezone"]
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise SettingsError("timezone must be a non-empty string")
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise SettingsError(
            f"unknown timezone: {timezone_name}"
        ) from exc


def _parse_json(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
