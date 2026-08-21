# Metadata Sync Fault Isolation Design

**Date:** 2026-08-21

**Status:** Approved design

## Context

`run_metadata_sync()` currently processes each year as one linear sequence:
DBLP papers, DBLP authors, provisional publications, search indexing, and
abstract-retry scheduling. An exception from DBLP paper or author collection
leaves that sequence immediately. The provisional sources for the same year
and all later years are therefore skipped.

The DBLP response reader also does not currently normalize
`http.client.IncompleteRead`. A truncated response can escape as a raw
exception instead of the domain-level `DblpError`, despite the existing retry
policy.

This behavior is too coarse for independent upstream sources. A temporary
DBLP outage must not prevent provisional records from being collected, while
local database and indexing failures must remain fatal.

## Goals

- Isolate recoverable upstream failures by year and processing stage.
- Always attempt applicable provisional sources after a DBLP failure.
- Continue later years after a recoverable failure in an earlier year.
- Preserve successfully committed paper metadata when author enrichment
  fails.
- Represent mixed outcomes explicitly as a partial success.
- Keep local persistence, configuration, backup, and indexing failures fatal.
- Rebuild the search index and enqueue abstract recovery for records written
  during a partial run.
- Preserve existing summary fields for current API consumers.

## Non-Goals

- Splitting DBLP and provisional collection into separately scheduled jobs.
- Rolling back successful upstream stages when another source fails.
- Retrying a partially successful job on the failed-job six-hour schedule.
- Changing source enablement, year selection, or provisional matching rules.
- Adding configurable per-source retry settings.

## Execution Model

Each selected year is processed through independent stages:

```text
DBLP paper fetch
  |-- success -> paper upsert -> optional DBLP author fetch and upsert
  `-- failure -> record DBLP error -> mark authors skipped
                                      |
                                      v
                         provisional source sync
                                      |
                                      v
                              next selected year
```

The scheduler records a stage result before moving to the next stage. A
recoverable DBLP error does not leave the yearly loop. Author collection runs
only when the DBLP upsert reports inserted or reconciled paper keys. An author
fetch error is recorded without removing the already committed papers.

Provisional synchronization keeps its current per-venue and per-source
isolation. A failed provisional adapter contributes an error report while
other applicable adapters continue.

After all years have been attempted, the scheduler updates the search schema
and index. If any papers were inserted and automatic abstract recovery is
enabled, it submits the existing abstract-retry request. These finalization
steps also run for a partial result.

## Transaction Boundaries

There is no transaction spanning the complete metadata job. Each existing
upsert operation owns its transaction and commits independently. This allows
successful sources to remain available when a separate upstream source
fails.

An upsert failure rolls back that operation and escapes as a fatal job error.
Backup creation, settings and venue loading, SQLite operations, search-index
maintenance, and abstract-request persistence are local integrity operations;
they are not converted into partial success.

## Error Classification

DBLP transport and response failures are normalized at the DBLP client
boundary. Existing timeout, URL, HTTP, and JSON errors remain covered, and
truncated HTTP responses such as `IncompleteRead` participate in the same
bounded retry policy. Exhausted retries raise `DblpError` with the original
exception chained for logs.

The scheduler degrades only domain errors that identify an upstream DBLP
failure. It does not catch arbitrary exceptions around a complete stage. This
prevents programming errors and local persistence failures from being
mistaken for expected source outages.

Provisional adapter failures continue to be represented by the existing
source reports. The scheduler enriches their errors with the year, stage,
venue, and source so the persisted job summary retains actionable context.

## Outcome States

Metadata jobs use four persisted states:

- `running`: the existing in-progress state.
- `completed`: every applicable data-fetch stage succeeded.
- `partial`: at least one applicable data-fetch stage succeeded and at least
  one recoverable source or stage error occurred.
- `failed`: a fatal local error occurred, or every applicable data-fetch stage
  failed.

`partial` is a completed scheduling attempt. Only `failed` uses the existing
shortened six-hour retry interval; `partial` waits for the normal configured
metadata interval.

When every applicable upstream stage fails, the failure retains the
aggregated source details rather than presenting only the last exception.

## Summary Contract

Existing top-level fields such as `years`, `sources`, `fetched`,
`prepublication_fetched`, `new_papers`, `new_keys`, `by_year`, `search_index`,
`backup`, and `abstract_request` remain available.

The summary adds a partial flag and structured errors. Each yearly record adds
stage reports while retaining its current flat counters for compatibility:

```json
{
  "partial": true,
  "errors": [
    {
      "year": 2026,
      "stage": "dblp",
      "source": "DBLP",
      "message": "response ended before all data was received"
    }
  ],
  "by_year": {
    "2026": {
      "dblp": {"status": "failed", "fetched": 0, "new": 0},
      "authors": {"status": "skipped", "reason": "dblp_failed"},
      "prepublication": {
        "status": "completed",
        "fetched": 12,
        "new": 4,
        "updated": 1
      }
    }
  }
}
```

Stage status values are `completed`, `partial`, `failed`, and `skipped`.
Skipped stages are neutral and do not by themselves make a run partial.

A partial job stores the structured errors in `summary_json`; the top-level
job `error` remains empty because the complete job did not fail. No database
migration is required because job status is already stored as text and
summaries are JSON.

## User Interface

The settings-page job history distinguishes all terminal outcomes:

- completed: green indicator and `成功`;
- partial: amber indicator and `部分成功`;
- failed: red indicator and `失败`.

The daily-update digest adds a `partial` state. It continues to expose the new
paper count and uses one of these messages:

- `发现 N 篇新论文，部分来源同步失败` when new papers were written;
- `未发现新论文，部分来源同步失败` when no new papers were written.

The reminder does not need to expose full exception text. Detailed structured
errors remain available in the job-status response for diagnosis.

## Components

- `openpaper/dblp.py` normalizes truncated response failures and applies the
  existing bounded retry behavior.
- `openpaper/scheduler.py` owns stage isolation, aggregation, outcome
  calculation, finalization, and scheduler retry semantics.
- `openpaper/settings.py` serializes partial metadata outcomes for the daily
  digest.
- `frontend/src/types.ts` adds the partial digest and job status variants.
- `frontend/src/App.tsx` renders partial labels and messages.
- `frontend/src/styles.css` adds the amber partial state without changing the
  successful and failed styles.

## Testing And Verification

Backend tests cover:

- a DBLP paper failure still invoking provisional sync for the same year;
- a recoverable failure in one year not blocking later years;
- an author fetch failure preserving papers and allowing provisional sync;
- one failed provisional source not blocking other sources;
- `IncompleteRead` retrying and becoming `DblpError` after exhaustion;
- database upsert, backup, and search-index failures remaining fatal;
- a partial result using the normal configured scheduling interval;
- all applicable fetch stages failing the job;
- partial-run inserts reaching the search index and abstract-retry queue;
- backward-compatible flat counts and the new structured error fields;
- daily-update messages for partial runs with and without new papers.

Frontend verification includes TypeScript compilation, the production Vite
build, and desktop and mobile checks of completed, partial, and failed job
history and reminder states.

The full Python suite runs before deployment. A worker smoke test uses mocked
or disposable upstream responses and a temporary database; verification does
not modify the live Docker volume.

## Rollout

The change ships in the application image without a database migration.
Existing completed and failed job history remains readable. New workers begin
writing `partial` only after the backend and frontend that understand the
state are deployed together.
