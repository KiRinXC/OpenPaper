# Scheduled Metadata and Official Prepublication Abstracts Design

## Goal

Run automated OpenPaper jobs on a stable local-time schedule, independent of
manual work, and collect abstracts from official prepublication pages before
using third-party metadata APIs.

## Scheduling

`update_hour` is a local calendar time, not an earliest-hour constraint. With
the current settings (`Asia/Shanghai`, `update_hour=3`, and 24-hour intervals),
each enabled automated job is due once for the local calendar day after 03:00.

- Manual and CLI jobs never satisfy or postpone an automated due period.
- A `completed` or `partial` scheduled run completes that day's period.
- A failed scheduled run is retried after six hours. A retry does not change
  the next calendar day's 03:00 due period.
- The worker remains single-process and non-preemptive. A job already running
  at 03:00 completes first; the metadata job starts on the next poll. Metadata
  keeps its existing priority ahead of abstract and affiliation jobs.
- Intervals shorter than 24 hours retain interval scheduling, but only
  scheduled runs affect their cadence. The daily setting is therefore stable
  at the selected local clock hour.

## Official-First Abstract Recovery

Prepublication ingestion continues to save abstracts embedded in the source
listing immediately. For records still missing an abstract, recovery uses this
order:

1. Official proceedings or prepublication paper page.
2. DOI-matched Semantic Scholar and OpenAlex records.
3. Semantic Scholar title matching, ACM Digital Library, and arXiv fallback.

The official stage runs only against the selected missing records' venue/year
scopes. Existing source-specific handlers remain authoritative. ICML 2026
adds a handler for the official virtual paper pages already stored as each
prepublication record's `document_url`; it extracts the displayed abstract and
records `icml` as the source. This covers the current 1,873 ICML provisional
records that remain without an abstract.

CCS 2026's official accepted-paper listing currently has neither paper detail
links nor abstracts. It remains eligible for the existing external fallbacks;
the system must not invent a page URL or mark the listing as an abstract
source.

## Error Handling and Provenance

An unavailable official page is recorded in the existing recovery source
report and does not prevent API fallbacks for other unresolved records. An
official abstract has normal text normalization and its source URL persisted
through the existing abstract-application path. No existing non-empty abstract
is replaced.

## Testing

- Add time-zone-aware scheduler tests for exact daily due periods, manual-run
  isolation, same-day completion, and six-hour retry after scheduled failure.
- Add recovery ordering coverage proving official recovery runs before the API
  provider and that provider work is skipped once the official stage resolves
  the selected paper.
- Add ICML virtual-page parser/application coverage using a representative
  official page fixture.
- Run targeted tests, the full backend suite, frontend production build, and
  `git diff --check`.

## Completion Criteria

- A manual metadata sync at noon does not suppress the following 03:00
  scheduled metadata sync.
- A successful or partial scheduled daily run is not repeated that day.
- Failed scheduled work retries after six hours without drifting the daily
  schedule.
- Missing ICML 2026 provisional abstracts are attempted from their official
  virtual pages before Semantic Scholar or OpenAlex.
- Docker can run the updated worker against the existing database without a
  schema-breaking migration.
