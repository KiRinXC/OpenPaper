# Metadata Sync Fault Isolation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep provisional publication synchronization running in the same year when DBLP fails, while recording an honest partial job outcome and preserving fatal local-error behavior.

**Architecture:** Normalize truncated DBLP responses at the client boundary, then process DBLP papers, DBLP authors, and provisional sources as explicit per-year stages. Recoverable domain errors become structured summary entries; SQLite, backup, indexing, and request-persistence errors continue to escape. The job executor persists `partial` as a normal scheduling attempt, and the existing settings UI renders the new outcome.

**Tech Stack:** Python 3, SQLite, pytest, FastAPI settings services, React 18, TypeScript, Vite, CSS.

---

### Task 1: Normalize truncated DBLP responses

**Files:**
- Modify: `openpaper/dblp.py:1-200`
- Test: `tests/test_dblp.py`

- [ ] **Step 1: Write the failing retry test**

Add imports for `IncompleteRead`, `patch`, `DblpError`, and
`fetch_sparql_json`, then add this test to `DblpTests`:

```python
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
```

- [ ] **Step 2: Run the test and verify RED**

Run:

```powershell
pytest -q tests/test_dblp.py::DblpTests::test_truncated_sparql_response_retries_then_raises_dblp_error
```

Expected: failure with an uncaught `http.client.IncompleteRead`.

- [ ] **Step 3: Add `IncompleteRead` to the retry boundary**

Import it and extend the existing recoverable exception tuple:

```python
from http.client import IncompleteRead

        except (
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            IncompleteRead,
        ) as exc:
            if attempt == attempts:
                raise DblpError(
                    f"DBLP SPARQL request failed after {attempts} attempts: {exc}"
                ) from exc
            delay = min(2 ** attempt, 30)
```

- [ ] **Step 4: Run the focused DBLP tests and verify GREEN**

Run:

```powershell
pytest -q tests/test_dblp.py
```

Expected: all DBLP tests pass.

- [ ] **Step 5: Commit the client-boundary fix**

```powershell
git add openpaper/dblp.py tests/test_dblp.py
git commit -m "Retry truncated DBLP responses"
```

### Task 2: Isolate metadata stages by year

**Files:**
- Modify: `openpaper/scheduler.py:25-220`
- Modify: `tests/test_scheduler.py`

- [ ] **Step 1: Add reusable scheduler test fixtures**

Add `_configure_years()` and `_prepublication_report()` helpers that create an
ASPLOS-only test database and return complete mock report dictionaries:

```python
def _configure_years(database: Path, start: int, end: int) -> None:
    upsert_sqlite(database, [_paper("conf/asplos/Existing26", "Existing")])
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
```

- [ ] **Step 2: Write failing DBLP and author isolation tests**

Add tests that configure 2025-2026, make the first DBLP call raise
`DblpError`, and assert provisional synchronization runs for both years. Add a
second test that returns one new DBLP paper, raises `DblpError` from
`fetch_year_authors`, and asserts the paper remains inserted while provisional
synchronization runs. Both summaries must contain `partial is True`, the
expected stage statuses, and structured `year`, `stage`, `source`, and
`message` error fields.

- [ ] **Step 3: Run the two tests and verify RED**

Run:

```powershell
pytest -q tests/test_scheduler.py -k "continues_after_dblp_failure or author_failure"
```

Expected: the DBLP exception leaves `run_metadata_sync()` before provisional
synchronization.

- [ ] **Step 4: Add stage result and fatal-failure types**

Import `DblpError` and add a failure type that carries the completed summary:

```python
class MetadataSyncError(SchedulerError):
    """Raised when every applicable metadata source failed."""

    def __init__(self, message: str, summary: dict[str, Any]) -> None:
        super().__init__(message)
        self.summary = summary
```

Add a helper that classifies the existing provisional report shape:

```python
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
```

- [ ] **Step 5: Replace the linear yearly sequence with explicit stages**

For each year, initialize failed-safe counters and stage dictionaries. Catch
`DblpError` only around `fetch_year()`. Run `upsert_sqlite()` in the `else`
branch so its exceptions remain fatal. Catch `DblpError` only around
`fetch_year_authors()`; call `upsert_authors()` in that branch's `else` block
so local integrity failures remain fatal. Call `sync_prepublication_sources()`
after both DBLP paths and classify its returned report with
`_prepublication_stage_status()`.

Accumulate structured errors in this exact shape:

```python
{
    "year": year,
    "stage": "dblp",
    "source": "DBLP",
    "message": str(exc),
}
```

Author failures use `stage: "authors"`. Provisional errors additionally copy
`venue`, `source`, and `url` from their source report. Increment a
`successful_stages` counter for completed DBLP stages and completed or partial
provisional stages.

Each `by_year` entry retains `fetched`, `new`, `dblp_new`, `dblp_reconciled`,
`prepublication_fetched`, `prepublication_new`, `prepublication_updated`, and
`prepublication_errors`, and adds `dblp`, `authors`, and `prepublication`
objects. Author stages use `skipped` with `reason: "dblp_failed"` or
`reason: "no_new_papers"` when they do not run.

- [ ] **Step 6: Finalize successful writes before deciding the outcome**

After the yearly loop, always call `ensure_search_schema()` and enqueue
`abstract_retry` when `new_keys` is non-empty and automatic abstracts are
enabled. Build the existing summary plus:

```python
"partial": bool(errors) and successful_stages > 0,
"errors": errors,
```

Raise `MetadataSyncError("all applicable metadata sources failed", summary)`
when `errors` is non-empty and `successful_stages == 0`; otherwise return the
summary.

- [ ] **Step 7: Add and run fatal-boundary tests**

Add one test where DBLP and the only provisional run both fail and assert a
`MetadataSyncError` with a structured summary. Add another where
`upsert_sqlite()` raises `sqlite3.OperationalError` and assert the error escapes
without being converted to partial success.

Run:

```powershell
pytest -q tests/test_scheduler.py
```

Expected: all scheduler tests pass.

- [ ] **Step 8: Commit stage isolation**

```powershell
git add openpaper/scheduler.py tests/test_scheduler.py
git commit -m "Isolate metadata synchronization stages"
```

### Task 3: Persist partial and failed summaries correctly

**Files:**
- Modify: `openpaper/scheduler.py:290-370`
- Modify: `tests/test_scheduler.py`

- [ ] **Step 1: Write failing executor outcome tests**

Patch `run_metadata_sync()` to return `{"partial": True, "errors": []}` and
call `run_job_once()` against a schema-initialized temporary database. Assert
the returned result and `job_runs.status` are both `partial`, and the stored
top-level error is null.

Patch it again to raise `MetadataSyncError("all applicable metadata sources failed", summary)`.
Assert `run_job_once()` raises, while the latest `job_runs` row has status
`failed`, contains the serialized summary, and stores the exception message.

- [ ] **Step 2: Run the executor tests and verify RED**

Run:

```powershell
pytest -q tests/test_scheduler.py -k "executor"
```

Expected: a returned partial summary is persisted as `completed`, and a raised
metadata error drops its summary.

- [ ] **Step 3: Derive and persist the terminal status**

After a job function returns, derive the status before `_finish_job()`:

```python
terminal_status = (
    "partial"
    if job_type == "metadata_sync" and summary.get("partial") is True
    else "completed"
)
```

Use `terminal_status` in both `_finish_job()` and the returned result. In the
exception handler, pass `exc.summary` to `_finish_job()` only when `exc` is a
`MetadataSyncError`; keep other exception summaries null.

- [ ] **Step 4: Document the normal scheduling interval**

Add a regression test that inserts a seven-hour-old `partial` metadata run and
asserts `_job_is_due(database, job_type="metadata_sync", interval_hours=24,
local_now=local_now, update_hour=3)` is false. Update the row to `failed` and
assert the same call is true. The current `_job_is_due()` branch already
shortens only `failed`, so production code should remain unchanged.

- [ ] **Step 5: Run and commit lifecycle tests**

```powershell
pytest -q tests/test_scheduler.py
git add openpaper/scheduler.py tests/test_scheduler.py
git commit -m "Persist partial metadata job outcomes"
```

### Task 4: Expose partial outcomes in the daily reminder and settings UI

**Files:**
- Modify: `openpaper/settings.py:620-690`
- Modify: `tests/test_search.py:1019-1120`
- Modify: `frontend/src/types.ts:130-175`
- Modify: `frontend/src/App.tsx:185-215,1230-1245,1830-1850`
- Modify: `frontend/src/styles.css:1-25,1690-1720,1885-1920`

- [ ] **Step 1: Write failing daily-digest tests**

Insert a current-day metadata run with status `partial` and summary
`{"new_papers": 3}`. Assert state `partial`, `new_count == 3`,
`has_new is True`, and message `发现 3 篇新论文，部分来源同步失败`. Repeat after
setting `new_papers` to zero and assert `未发现新论文，部分来源同步失败`.

- [ ] **Step 2: Run the digest test and verify RED**

```powershell
pytest -q tests/test_search.py -k "partial_metadata"
```

Expected: the partial run falls through to the `not_run` digest state.

- [ ] **Step 3: Serialize the partial digest state**

In `_daily_digest_item()`, parse the summary for both `completed` and
`partial`. For partial metadata, return state `partial`, retain the new-paper
count, and use the approved warning message. Keep completed handling unchanged.

- [ ] **Step 4: Add frontend types and labels**

Define `JobRunStatus` as `"running" | "completed" | "partial" | "failed"`,
use it for `JobRun.status`, and add `"partial"` to `DailyUpdateState`.

Add `partial: "部分成功"` to the daily reminder labels. Add a
`jobStatusLabel()` helper that maps completed, partial, running, and failed to
`成功`, `部分成功`, `进行中`, and `失败`, then use it in job history.

- [ ] **Step 5: Add stable amber styling**

Add semantic `--warning` and `--warning-soft` tokens. Use them for
`.job-status.is-partial` and `.daily-update-state.is-partial`. Give the job
history status-text column at least 56px so `部分成功` cannot overlap the time.
Give running jobs a neutral status dot rather than the default failure color.

- [ ] **Step 6: Run backend and frontend verification**

```powershell
pytest -q tests/test_search.py -k "daily_update"
npm run build --prefix frontend
```

Expected: focused tests pass and Vite completes without TypeScript errors.

- [ ] **Step 7: Commit the user-visible outcome**

```powershell
git add openpaper/settings.py tests/test_search.py frontend/src/types.ts frontend/src/App.tsx frontend/src/styles.css
git commit -m "Show partial metadata sync outcomes"
```

### Task 5: Complete verification and deployment handoff

**Files:**
- Verify: `openpaper/dblp.py`
- Verify: `openpaper/scheduler.py`
- Verify: `openpaper/settings.py`
- Verify: `frontend/src/`
- Verify: `tests/`

- [ ] **Step 1: Run formatting and diff checks**

```powershell
git diff --check
```

Expected: exit code 0.

- [ ] **Step 2: Run the complete Python suite**

```powershell
pytest -q
```

Expected: all tests pass with zero failures.

- [ ] **Step 3: Run the production frontend build**

```powershell
npm run build --prefix frontend
```

Expected: TypeScript and Vite finish with exit code 0.

- [ ] **Step 4: Inspect the partial states at desktop and narrow widths**

Start Vite against the local API, render settings history and the daily update
reminder with fixture responses containing `partial`, and verify that labels,
times, and status chips do not overlap at 1440px and 500px widths.

- [ ] **Step 5: Review the final commits and working tree**

```powershell
git status --short --branch
git log --oneline -8
```

Expected: the feature branch is clean and contains separate commits for DBLP
transport, scheduler isolation, lifecycle status, and UI reporting.
