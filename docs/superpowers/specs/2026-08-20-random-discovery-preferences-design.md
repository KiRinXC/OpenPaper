# Random Discovery Preferences Design

**Date:** 2026-08-20

**Status:** Approved design

## Context

OpenPaper currently selects the home page's random discovery paper uniformly
from all active, in-scope papers that have an abstract. This makes venues with
larger paper collections appear more frequently and offers no way to prefer
older or newer work.

The new preferences affect only random discovery. Search results, filters,
facets, normal result ordering, metadata collection, and abstract or
affiliation jobs keep their current behavior. Provisional papers participate
without a separate switch and use their configured conference year, so a
current-year provisional paper is treated as recent work.

## Goals

- Let the user assign every configured venue a recommendation weight from
  `0.0` through `1.0` in `0.1` increments.
- Let the user select a year preference from old (`0.0`) through neutral
  (`0.5`) to recent (`1.0`) in `0.1` increments.
- Prevent venue collection size from changing the venue-level probability.
- Preserve the existing source enablement and collection semantics.
- Upgrade an existing SQLite database in place without replacing its data.
- Keep random discovery responsive with the current dataset and as it grows.

## Non-Goals

- Reordering search results or the unfiltered paper list.
- Learning preferences from clicks or maintaining recommendation history.
- Adding a provisional-paper preference or exclusion switch.
- Changing which sources the metadata worker collects.
- Building a cached or periodically generated recommendation pool.

## User Interface

The settings page adds a `Random discovery preferences` section after the
existing venue scope section. The approved layout has one global year control
followed by venue controls grouped into AI, security, and architecture.

The year control is a range input with `min=0`, `max=1`, and `step=0.1`. It
shows old, neutral, and recent anchors and always displays the exact stored
value. Values below `0.5` are labelled old-biased, `0.5` is labelled neutral,
and values above `0.5` are labelled recent-biased.

Each venue row contains the acronym, current in-scope paper count, a range
input with `min=0`, `max=1`, and `step=0.1`, and the exact value. A value of
`0.0` is also labelled `Not recommended`. It does not disable metadata
collection and does not remove the venue from search.

The section's reset command changes only the unsaved draft. It resets the year
preference to `0.5` and every venue weight to `1.0`. The existing page-level
save command persists the changes. Existing revision-conflict and validation
notices remain the single place for save errors.

Range inputs retain native keyboard behavior. At narrow widths the three venue
groups stack into one column; desktop uses three columns. The numeric output
has a stable width so moving a slider does not shift the layout.

## Persistence Model

`system_settings` gains one column:

```sql
recommendation_year_bias REAL NOT NULL DEFAULT 0.5
```

`source_settings` gains one column:

```sql
recommendation_weight REAL NOT NULL DEFAULT 1.0
```

Schema initialization detects each column with `PRAGMA table_info` and adds a
missing column with `ALTER TABLE`. This migration is idempotent and assigns the
defaults to all existing rows. It does not rebuild either table or modify
existing scope, automation, or source enablement settings.

SQLite cannot add new table-level constraints to an existing table without a
rebuild. Application validation therefore enforces that stored values are
finite numbers from `0.0` through `1.0` and exact multiples of `0.1` within a
small floating-point tolerance. Reads also reject invalid persisted values
with `SettingsError` rather than silently changing them.

At least one enabled source must have a recommendation weight greater than
zero. A settings update evaluates this rule against the enabled-source and
weight values in the same request, then writes both tables in one transaction.
The existing `revision` comparison protects the combined update from stale
writes.

## Settings API

`GET /api/settings` adds `recommendation_year_bias` to the `settings` object
and `recommendation_weight` to every item in `sources`.

`PUT /api/settings` accepts:

```json
{
  "revision": 3,
  "recommendation_year_bias": 0.7,
  "recommendation_weights": {
    "NeurIPS": 0.8,
    "ICML": 0.8,
    "ICLR": 0.9,
    "AAAI": 0.5
  }
}
```

The weight map may be omitted for a partial update. When present, it must be
an object, must contain every configured venue exactly once, and venue names
are canonicalized with the existing acronym logic. Unknown, duplicated after
canonicalization, or missing venues are rejected. Requiring a complete map
prevents an old client or partial UI state from accidentally resetting venue
preferences.

Invalid types, ranges, steps, or an all-zero effective enabled set return
HTTP 400 through the existing `SettingsError` path. A revision conflict
continues to return HTTP 409. Successful writes return the complete updated
settings response.

## Recommendation Algorithm

Random discovery keeps the current eligibility rules:

- `papers.is_in_scope = 1`;
- paper year is inside the active year range;
- its venue is enabled in `source_settings`;
- its abstract is present, using `abstract_status = 'found'` when available.

It then performs two-stage weighted selection.

### Venue Selection

The service queries eligible candidate counts grouped by venue and year.
Venues with no eligible candidates or a recommendation weight of `0.0` are
removed. One venue is selected using its configured weight alone. Candidate
count is deliberately absent from this step, so equally weighted venues have
the same venue-level probability even when their collection sizes differ.

### Year Selection

For the selected venue, let `t` be a year's normalized position within the
active candidate-year range:

```text
t = (year - minimum_year) / (maximum_year - minimum_year)
```

When only one candidate year exists, `t` is `0.5`. Let `b` be the stored year
preference. The per-paper year factor is:

```text
factor = 4 ** ((2 * b - 1) * (2 * t - 1))
```

At `b = 0.5`, every factor is `1`, so papers within the venue are uniformly
distributed. At `b = 1.0`, a paper at the newest endpoint has sixteen times
the weight of a paper at the oldest endpoint; `b = 0.0` reverses the ratio.
Intermediate values change the preference smoothly without excluding middle
years.

A year is selected with weight `eligible_paper_count * factor`. The service
then chooses a uniformly random offset within that venue and year and fetches
one row ordered by stable `rowid`. This produces the intended per-paper
distribution without sorting all eligible rows with `ORDER BY RANDOM()`.

Official provisional records use the same `papers.year` calculation as
published records. They receive no status-specific boost or penalty.

## Components And Data Flow

`openpaper/settings.py` owns schema migration, serialization, request
validation, and atomic persistence. `openpaper/search.py` owns candidate
aggregation and weighted selection. Small pure helpers perform weighted choice
and calculate year factors; they accept an injected random number generator so
tests are deterministic. Production calls use Python's default system-seeded
generator.

`openpaper/web.py` keeps the existing `GET /api/papers/random` route and
response shape. It invokes the preference-aware search function and continues
to return `Cache-Control: no-store`. No random preference values need to be
sent with each discovery request because they are read from SQLite.

`frontend/src/types.ts` extends the settings and source response types.
`frontend/src/App.tsx` keeps the preferences in the existing settings draft
and sends the complete venue-weight map with the existing save request. The
random discovery component and its request URL do not change.

## Failure Handling

If no eligible candidates remain after active-scope and recommendation-weight
filtering, the random endpoint returns its existing HTTP 404 response with a
more specific detail indicating that no paper matches the recommendation
settings. A venue that has weight but no eligible papers is simply excluded
from that request's normalization.

Settings reads fail explicitly if persisted preference values are invalid.
Settings writes remain transactional: validation runs before the transaction,
and the system row plus all source rows commit together. A failed update leaves
the previous preferences intact.

## Performance

The candidate aggregation uses the existing random-candidate index, extended
only if query-plan verification shows that the new grouping needs an index
including venue and year. The algorithm returns grouped counts rather than
materializing paper rows. Final selection reads one row using the chosen
venue, year, and random offset.

No recommendation cache is introduced. This avoids cache invalidation when
settings or metadata change and is appropriate for a single-user library of
approximately 77,000 papers.

## Testing And Verification

Backend tests cover:

- idempotent migration from the pre-feature schema and preservation of current
  settings;
- default serialization (`0.5` year bias and `1.0` venue weights);
- successful atomic updates and revision conflicts;
- rejection of non-numeric, non-finite, out-of-range, off-step, incomplete,
  unknown, duplicate, and all-zero effective weights;
- venue selection independent of venue candidate count;
- zero-weight and empty-candidate venue exclusion;
- neutral, old-biased, and recent-biased year selection boundaries;
- a provisional current-year paper participating as a recent candidate;
- HTTP settings response fields and random endpoint behavior.

The complete Python test suite runs after implementation. The existing web API
test also runs in an environment containing the declared FastAPI dependencies.

Frontend verification includes TypeScript compilation and the production Vite
build. The settings page is checked at desktop and mobile widths for stable
slider labels, grouping, overflow, reset behavior, keyboard operation, save
errors, and a `0.0` venue weight.

Before deployment, the migration and a random-discovery smoke test run against
a disposable copy of the migrated 2026-08-17 runtime database. The source
database and Docker volume are not modified by verification.

## Rollout

The feature ships as an application image rebuild. On startup, existing
databases receive the two defaulted columns and preserve current behavior:
all venue weights are equal and the year preference is neutral. The live
Docker volume remains the authoritative runtime database; the copied Windows
database remains a verified snapshot until the deployment procedure is
separately approved.
