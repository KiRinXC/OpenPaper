# Official Source URL Audit and Metadata Refresh Design

## Goal

Replace stale official prepublication URLs, verify all configured conference
sources against their current official pages, and validate a full metadata
refresh without risking the accumulated WSL Docker database.

## Scope

- Audit the configured prepublication URLs for all 12 venues in
  `config/venues.json`.
- Change only confirmed stale or incomplete official URLs.
- Use the existing venue-specific adapters and source identity deduplication.
- Do not add search-engine discovery, unofficial mirrors, or a new source type.
- Preserve the current Docker named volume and create a SQLite backup before
  any write during the refresh.

## Source Audit

For each configured source, record HTTP status, final URL, page title, parser
record count, and parser errors. A source is considered valid when its official
page is reachable and the existing adapter extracts at least one valid paper
record. A stale URL is replaced only when the venue's official navigation
provides a canonical replacement.

The confirmed USENIX Security 2026 replacement is:

```text
https://www.usenix.org/conference/usenixsecurity{year_short}/technical-sessions
```

The obsolete Cycle 2 and generic accepted-papers URLs are removed. The
Technical Sessions page contains both cycles and the complete author and
abstract fields used by the existing USENIX parser.

The obsolete NeurIPS proceedings URL is replaced with the current official
accepted-papers page:

```text
https://neurips.cc/Conferences/{year}/AcceptedPapersInitial
```

The NeurIPS 2026 page currently reports zero accepted papers, so a zero-record
source result is expected until the conference publishes its list.

## Data Flow

1. Stop the WSL `web` and `worker` containers while retaining
   `openpaper_openpaper-data`.
2. Use SQLite online backup into `/app/data/backups`.
3. Run source-level tests and a real 2026 metadata synchronization using the
   updated configuration.
4. Verify the sync summary, paper counts, publication statuses, search index,
   and database integrity.
5. Rebuild and start `web` and `worker`, then verify health and API behavior.

## Error Handling

An individual stale or unavailable source remains isolated and is reported in
the job summary. The refresh is successful when all configured source stages
that are currently published complete; a source that has not published a
year-specific page may still be reported as a source-level partial result.
Local SQLite, backup, or search-index failures remain fatal.

## Testing

- Add a configuration regression test asserting the canonical USENIX URL set.
- Add or update parser coverage for Technical Sessions author and abstract
  extraction.
- Run the full Python test suite and frontend production build.
- Run a real metadata sync against the backed-up WSL database.
- Rebuild Docker and verify `/api/health`, `/api/settings`, random discovery,
  favicon delivery, paper counts, and `PRAGMA integrity_check`.

## Completion Criteria

- No confirmed stale URL remains in the configured sources.
- USENIX Technical Sessions records are ingested with authors and abstracts.
- The real sync reports its per-venue outcomes and reaches a terminal status.
- Docker is healthy on port `8000` with the existing accumulated data intact.
- All tests pass, the worktree is clean, and the changes are pushed to GitHub.
