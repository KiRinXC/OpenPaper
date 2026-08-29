# Favorites, Daily Venue Updates, and NeurIPS Retrieval Design

## Goal

Make OpenPaper reliably distinguish expected source unavailability from real
metadata retrieval failures, add durable single-list favorites, expose which
venues received meaningful paper updates today, and let the random discovery
abstract expand in place.

## Confirmed Product Behavior

- Favorites are stored in the server-side SQLite database and survive browser
  changes, Docker restarts, and provisional-to-published paper reconciliation.
- Favorites use one list with no categories.
- A venue shows a green dot when at least one of its papers received a
  meaningful update during the current `Asia/Shanghai` calendar day.
- The dot is a daily status, not an unread state. It disappears automatically
  on the next local day and is not cleared by clicking the venue.
- Selecting one or more venues puts today's matching updates first.
- Random discovery keeps a short abstract by default and supports expanding
  and collapsing the full abstract. Selecting another random paper resets the
  abstract to its collapsed state.

## Observed Retrieval Failure

The scheduled metadata run on 2026-08-29 completed DBLP collection and most
prepublication collection, but it was marked `partial` because the NeurIPS
2026 `AcceptedPapersInitial` page returned no paper records.

Two conditions overlap:

1. NeurIPS 2026 author notification is scheduled for 2026-09-24, so an empty
   accepted-paper page on 2026-08-29 is expected and must not be reported as a
   retrieval failure.
2. The configured `proceedings_index` adapter expects legacy links containing
   `Abstract`. The current NeurIPS accepted-paper page uses `maincard` event
   cards instead. Against the populated 2025 page, the legacy parser returns
   zero records, while the existing card parser pattern identifies 5,860
   papers.

The fix must address both conditions. Merely suppressing the current error
would leave the source unable to ingest papers after they are published.

## Data Model

### Meaningful content update time

Add `papers.content_updated_at` and an index suitable for venue/day queries.
This timestamp changes only when user-visible paper content changes:

- a paper is first inserted;
- title, venue/year identity, DOI, official document URL, PDF URL, track, or
  publication status changes;
- an abstract is first added or its stored content changes;
- displayed authors change; or
- displayed author affiliations or institutions change.

Routine full-source scans, `last_seen_at` updates, unsuccessful abstract or
affiliation attempts, retry status changes, and favorite changes do not update
`content_updated_at`.

Write paths compare normalized old and new values before changing the content
timestamp. Existing rows are backfilled from an existing stored timestamp,
never from migration time, so deploying the migration does not make every
venue appear newly updated.

### Favorites

Add a `favorites` table with:

- `paper_id TEXT PRIMARY KEY`;
- `created_at TEXT NOT NULL`.

The table keys by stable `paper_id`, not mutable `dblp_key`. Reconciliation may
replace a provisional `local/...` storage key with a DBLP key while retaining
the same `paper_id`, so the favorite remains attached to the paper. Favorite
queries join against the current `papers` row and never depend on a stale
storage key.

Schema initialization remains idempotent and runs through the existing web and
worker startup path. The existing SQLite backup covers favorites because they
live in the same database.

## Backend Interfaces

All serialized paper payloads add:

- `is_favorite: boolean`;
- `content_updated_at: string | null`;
- `updated_today: boolean`.

The API adds:

- `GET /api/favorites?page=<n>&page_size=<n>`: return favorites ordered by
  `created_at DESC`, using the existing paginated paper response shape;
- `PUT /api/favorites/{paper_id}`: idempotently create a favorite and return
  its state; and
- `DELETE /api/favorites/{paper_id}`: idempotently remove a favorite and
  return its state.

`GET /api/facets` adds `updated_today` and `today_update_count` to every venue.
The server reads the configured system timezone and converts the local day to
UTC bounds for database comparisons. The same bounds drive paper-level
`updated_today` and search ordering, keeping the dot, badges, and results
consistent.

When at least one venue filter is active, search results order today's matching
papers before older matches. Within today's group, newer
`content_updated_at` values come first. After that grouping, keyword searches
retain relevance ordering, while author and filter-only searches retain their
existing year/title ordering.

## NeurIPS Source Handling

Add a source-specific `neurips_schedule` adapter and configure the NeurIPS
prepublication source to use it.

The adapter:

- parses `maincard_<event-id>` cards;
- extracts the card title and authors;
- stores the official virtual page
  `https://neurips.cc/virtual/{year}/poster/{event-id}` as the document URL;
  and
- produces normal provisional paper records for ingestion and later DBLP
  reconciliation.

An HTTP-success page that is recognizably the accepted-paper shell but contains
no event cards is reported as `not_available`, with zero records and no source
error. HTTP/network failures remain errors. A page containing expected card
markers but yielding zero parsed records is a parser failure and remains an
error, preventing markup regressions from being silently hidden.

Official abstract enrichment accepts NeurIPS virtual-paper URLs in addition to
legacy proceedings hosts. The existing proceedings-page parser already
recognizes the virtual page title and abstract structure; the stored official
URL and source provenance are retained. An unavailable official detail page
does not block other unresolved papers or later API fallbacks.

## Frontend Interaction

### Navigation and favorites

Add a `收藏` entry beside `设置` in the shared header. `/favorites` shows a
single paginated list ordered by favorite time, with no category UI.

Search cards and the random discovery card show the same favorite control. It
displays a clear saved/unsaved state and is keyboard accessible. The UI may
optimistically switch state, but it must roll back and show an error when the
request fails. Removing a favorite from `/favorites` removes that card from the
visible list without a full-page reload.

### Venue update awareness

Each venue row in the desktop filter and mobile drawer shows a small green dot
at the upper-right, near its count, when `updated_today` is true. Accessible
text exposes `today_update_count`; meaning must not depend on color alone.

Selecting one or more venues uses the existing filtering interaction. Matching
papers updated today appear first and carry a `今日更新` badge. The venue
dot remains visible for the local day after selection because it is not an
unread-state control.

### Random discovery abstract

The discovery card initially renders the existing approximately 300-character
preview. A long abstract displays `展开摘要`; expansion renders the full
normalized abstract in place and changes the control to `收起摘要`.
Loading a different random paper resets expansion before displaying the next
paper. Short or missing abstracts do not show the expansion control.

## Error Handling

- A favorite request for a missing paper returns HTTP 404.
- Invalid pagination returns HTTP 400.
- SQLite availability or lock failures return HTTP 503 without claiming a
  successful favorite operation.
- Frontend favorite failures restore the previous state and keep the paper
  visible.
- Expected NeurIPS non-publication is a successful no-op and does not downgrade
  metadata sync to `partial`.
- NeurIPS HTTP failures and confirmed parser mismatches remain source errors
  and continue to produce `partial` metadata status when other sources work.
- Invalid configured timezones use the existing settings error path rather
  than silently calculating the wrong day.

## Testing

Implementation follows red-green-refactor and adds coverage for:

- a populated NeurIPS card fixture with title, authors, event ID, and virtual
  detail URL;
- an empty accepted-paper shell returning `not_available` without errors;
- markup containing card markers but no parseable card returning an error;
- NeurIPS virtual-page official abstract provenance;
- meaningful-content timestamps changing for inserts and real field changes
  but not routine re-fetches or failed retries;
- Shanghai local-day bounds and the next-day disappearance of venue dots;
- venue facet update counts and today-first ordering for filter-only, keyword,
  and author result paths;
- idempotent favorite create/delete, pagination, missing-paper behavior, and
  persistence through a provisional-to-DBLP rekey;
- consistent `is_favorite` state in search, random, detail, and favorites
  responses;
- required frontend routes, labels, badges, controls, and accessible state;
  and
- random abstract expansion/reset behavior through production build checks.

Verification includes focused tests, the full backend suite, frontend
production build, `python -m compileall -q openpaper`, `git diff --check`, and
Docker health checks.

## Deployment and Completion Criteria

Before updating the live WSL services, create a timestamped SQLite backup and
preserve the existing named volume. Rebuild the web and worker images, verify
their health, and perform a small real-source NeurIPS check without bulk
rewriting live data.

The work is complete when:

- the current unpublished NeurIPS page no longer creates a false retrieval
  failure;
- a populated NeurIPS page yields usable provisional paper records and an
  official abstract path;
- routine scans create no false venue dots;
- real paper or abstract updates illuminate only affected venues for the
  Shanghai local day and are ordered first after venue selection;
- favorites survive Docker restart and paper reconciliation;
- search, random discovery, and the favorites page keep favorite state
  consistent; and
- random discovery abstracts expand, collapse, and reset on paper change.
