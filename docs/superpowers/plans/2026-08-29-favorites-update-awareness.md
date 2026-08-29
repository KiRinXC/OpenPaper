# Favorites and Update Awareness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix false NeurIPS retrieval failures, track meaningful daily paper changes, add durable favorites, and expose the approved update/favorite/abstract interactions in the web UI.

**Architecture:** A focused `activity` module owns meaningful-change schema and local-day calculations, while a focused `favorites` module owns persistent favorite mutations. Existing search serialization composes both states into paper responses. NeurIPS gets a source-specific schedule adapter, and the React application consumes the extended API without adding a client-side persistence layer.

**Tech Stack:** Python 3.10, SQLite, FastAPI, pytest, React 18, TypeScript, Vite, Docker Compose.

---

## File Structure

- Create `openpaper/activity.py`: content timestamp schema, SQL triggers, local-day bounds, and affiliation-change helpers.
- Create `openpaper/favorites.py`: favorites schema and idempotent create/delete operations.
- Modify `openpaper/venues.py`: register the NeurIPS schedule adapter.
- Modify `config/venues.json`: select the NeurIPS schedule adapter.
- Modify `openpaper/publications.py`: parse/fetch NeurIPS cards and mark affiliation changes.
- Modify `openpaper/official.py`: accept NeurIPS virtual detail pages for official abstract recovery.
- Modify `openpaper/settings.py`: initialize activity and favorite schemas.
- Modify `openpaper/dblp.py`, `openpaper/abstracts.py`, and `openpaper/affiliations.py`: invoke meaningful-change tracking at mutation boundaries.
- Modify `openpaper/search.py`: return activity/favorite state, venue counts, today-first ordering, and favorite lists.
- Modify `openpaper/web.py`: expose favorite endpoints and page listing.
- Modify `frontend/src/types.ts`, `frontend/src/App.tsx`, and `frontend/src/styles.css`: render favorites, venue dots, today badges, and expandable random abstracts.
- Modify `tests/test_publications.py`, `tests/test_official.py`, `tests/test_search.py`, and `tests/test_frontend_assets.py`: cover all new behavior.

### Task 1: NeurIPS Source State and Current Markup

**Files:**
- Modify: `openpaper/venues.py`
- Modify: `config/venues.json`
- Modify: `openpaper/publications.py`
- Modify: `openpaper/official.py`
- Test: `tests/test_venues.py`
- Test: `tests/test_publications.py`
- Test: `tests/test_official.py`

- [ ] **Step 1: Write failing adapter and parser tests**

Add tests equivalent to:

```python
def test_neurips_schedule_parses_current_cards() -> None:
    records = parse_neurips_schedule(
        '''
        <div class="maincard poster" id="maincard_119235">
          <div class="maincardBody">A Current NeurIPS Paper</div>
          <div class="maincardFooter">Alice Example ⋅ Bob Example</div>
        </div>
        ''',
        year=2025,
    )
    assert records == [{
        "source_id": "119235",
        "title": "A Current NeurIPS Paper",
        "authors": [
            {"name": "Alice Example", "affiliations": []},
            {"name": "Bob Example", "affiliations": []},
        ],
        "year": 2025,
        "url": "https://neurips.cc/virtual/2025/poster/119235",
        "track": "Poster",
    }]


def test_neurips_unpublished_shell_is_not_an_error() -> None:
    with patch("openpaper.publications._request_text") as request:
        request.return_value = "<h1>NeurIPS 2026 Accepted Papers</h1>"
        records, errors, status = fetch_neurips_schedule_records(
            _neurips_source(), year=2026
        )
    assert records == []
    assert errors == []
    assert status == "not_available"


def test_neurips_card_markup_regression_is_an_error() -> None:
    with patch("openpaper.publications._request_text") as request:
        request.return_value = '<div id="maincard_broken"></div>'
        records, errors, status = fetch_neurips_schedule_records(
            _neurips_source(), year=2026
        )
    assert records == []
    assert status == "error"
    assert "could not parse" in errors[0]["error"]
```

Extend official URL coverage with a virtual NeurIPS page and assert the parsed
abstract keeps `neurips_proceedings` provenance.

- [ ] **Step 2: Run the focused tests and verify RED**

Run:

```powershell
python -m pytest tests/test_venues.py tests/test_publications.py tests/test_official.py -q
```

Expected: failures because `neurips_schedule`, `parse_neurips_schedule`, and
virtual-page acceptance do not exist.

- [ ] **Step 3: Implement the source-specific adapter**

Register `neurips_schedule`, change the venue config, and implement:

```python
def parse_neurips_schedule(text: str, *, year: int) -> list[dict[str, Any]]:
    parser = _IcmlScheduleParser(year=year)
    parser.feed(text)
    parser.close()
    return [
        {
            "source_id": card["source_id"],
            "title": card["title"],
            "authors": [
                {"name": name, "affiliations": []}
                for name in _split_icml_authors(card["authors"])
            ],
            "year": year,
            "url": (
                f"https://neurips.cc/virtual/{year}/poster/"
                f"{card['source_id']}"
            ),
            "track": card["track"],
        }
        for card in parser.cards
    ]
```

`fetch_neurips_schedule_records` returns `(records, errors, source_status)`.
It returns `not_available` for a recognized empty accepted-paper shell, `error`
for HTTP failures or card markers without parsed cards, and `available` when
records exist. Include `source_status` in the per-source report.

Allow `neurips.cc` URLs whose path matches `/virtual/<year>/poster/<id>` in
official enrichment.

- [ ] **Step 4: Run the focused tests and verify GREEN**

Run the Step 2 command. Expected: all selected tests pass.

- [ ] **Step 5: Commit the NeurIPS fix**

```powershell
git add config/venues.json openpaper/venues.py openpaper/publications.py openpaper/official.py tests/test_venues.py tests/test_publications.py tests/test_official.py
git commit -m "Fix NeurIPS prepublication source handling"
```

### Task 2: Meaningful Content Activity Schema

**Files:**
- Create: `openpaper/activity.py`
- Modify: `openpaper/settings.py`
- Modify: `openpaper/dblp.py`
- Modify: `openpaper/affiliations.py`
- Modify: `openpaper/publications.py`
- Test: `tests/test_search.py`
- Test: `tests/test_dblp.py`
- Test: `tests/test_publications.py`

- [ ] **Step 1: Write failing meaningful-change tests**

Cover these assertions:

```python
ensure_activity_schema(connection)
original = connection.execute(
    "SELECT content_updated_at FROM papers WHERE dblp_key = ?", (key,)
).fetchone()[0]

# Re-upserting identical metadata must not change content activity.
upsert_sqlite(database, [same_record])
assert _content_time(database, key) == original

# Changing title or adding an abstract must advance activity.
upsert_sqlite(database, [{**same_record, "title": "Changed title"}])
assert _content_time(database, key) > original
```

Add an affiliation test that applies the same canonical affiliation set twice
and asserts the second application does not advance `content_updated_at`, then
changes one displayed institution and asserts it does.

- [ ] **Step 2: Run the focused tests and verify RED**

```powershell
python -m pytest tests/test_dblp.py tests/test_publications.py tests/test_search.py -q
```

Expected: failures because the activity schema and timestamp do not exist.

- [ ] **Step 3: Implement activity schema and triggers**

Create `openpaper/activity.py` with:

```python
def ensure_activity_schema(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(papers)")}
    if "content_updated_at" not in columns:
        connection.execute("ALTER TABLE papers ADD COLUMN content_updated_at TEXT")
    connection.execute(
        """
        UPDATE papers
        SET content_updated_at = COALESCE(first_seen_at, updated_at)
        WHERE content_updated_at IS NULL
        """
    )
    connection.executescript(PAPER_ACTIVITY_TRIGGERS)
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_papers_venue_activity "
        "ON papers (venue, content_updated_at DESC)"
    )
```

The insert trigger uses `COALESCE(NEW.first_seen_at, NEW.updated_at)`.
The update trigger advances the timestamp only when visible paper columns differ
under SQLite `IS NOT` comparisons. Export helpers that snapshot the ordered
displayed affiliation tuple and mark the paper only when the before/after
tuples differ.

Call `ensure_activity_schema` from system schema initialization and DBLP table
initialization. Wrap OpenAlex and official affiliation replacement with the
before/after helper. The existing abstract and `authors_json` writes are
covered by the paper update trigger.

- [ ] **Step 4: Run the focused tests and verify GREEN**

Run the Step 2 command. Expected: all selected tests pass.

- [ ] **Step 5: Commit activity tracking**

```powershell
git add openpaper/activity.py openpaper/settings.py openpaper/dblp.py openpaper/affiliations.py openpaper/publications.py tests/test_dblp.py tests/test_publications.py tests/test_search.py
git commit -m "Track meaningful paper content updates"
```

### Task 3: Daily Venue State and Today-First Search

**Files:**
- Modify: `openpaper/activity.py`
- Modify: `openpaper/search.py`
- Test: `tests/test_search.py`

- [ ] **Step 1: Write failing local-day, facet, serialization, and sorting tests**

Use a fixed `2026-08-29T12:00:00+08:00` clock. Insert one paper updated just
inside the Shanghai day and another just before it. Assert:

```python
facets = get_search_facets(database, now=now)
ccs = next(item for item in facets["venues"] if item["id"] == "CCS")
assert ccs["updated_today"] is True
assert ccs["today_update_count"] == 1

items = search_papers(database, venues=["CCS"], now=now)["items"]
assert items[0]["updated_today"] is True
assert items[0]["content_updated_at"] == inside_timestamp
```

Advance `now` one Shanghai day and assert the green-dot fields are false/zero.
Add keyword and author cases proving the today cohort comes first and the
existing relevance/year order remains within the older cohort.

- [ ] **Step 2: Run the focused tests and verify RED**

```powershell
python -m pytest tests/test_search.py -q
```

Expected: missing parameters/fields and incorrect ordering.

- [ ] **Step 3: Implement local-day bounds and query composition**

Add:

```python
def local_day_utc_bounds(
    connection: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> tuple[str, str]:
    timezone_name = _configured_timezone(connection)
    zone = ZoneInfo(timezone_name)
    current = (now or datetime.now(timezone.utc)).astimezone(zone)
    start = datetime.combine(current.date(), time.min, tzinfo=zone)
    end = start + timedelta(days=1)
    return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()
```

Aggregate venue update counts with a conditional sum. Load bounds once per
request and pass them to `_serialize_paper`. When venue filters are active,
prepend a `CASE` expression for today's range to each existing order clause,
then order the today cohort by `content_updated_at DESC`.

- [ ] **Step 4: Run the focused tests and verify GREEN**

Run the Step 2 command. Expected: all search tests pass.

- [ ] **Step 5: Commit daily update awareness**

```powershell
git add openpaper/activity.py openpaper/search.py tests/test_search.py
git commit -m "Expose daily venue update awareness"
```

### Task 4: Persistent Favorites API

**Files:**
- Create: `openpaper/favorites.py`
- Modify: `openpaper/settings.py`
- Modify: `openpaper/search.py`
- Modify: `openpaper/web.py`
- Test: `tests/test_search.py`

- [ ] **Step 1: Write failing schema, mutation, listing, and rekey tests**

Add tests equivalent to:

```python
saved = set_favorite(database, paper_id, favorite=True)
assert saved == {"paper_id": paper_id, "is_favorite": True}
assert set_favorite(database, paper_id, favorite=True) == saved

listed = get_favorite_papers(database)
assert listed["items"][0]["paper_id"] == paper_id
assert listed["items"][0]["is_favorite"] is True

_rekey_paper(connection, provisional_key, dblp_key)
assert get_favorite_papers(database)["items"][0]["dblp_key"] == dblp_key
```

API tests cover PUT, DELETE, repeated calls, pagination validation, missing
papers, and `is_favorite` in search/random/detail responses.

- [ ] **Step 2: Run the focused tests and verify RED**

```powershell
python -m pytest tests/test_search.py -q
```

Expected: imports and routes are missing.

- [ ] **Step 3: Implement favorite persistence and API composition**

Create:

```python
class FavoriteError(RuntimeError):
    pass


class FavoritePaperNotFound(FavoriteError):
    pass


def ensure_favorite_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS favorites (
            paper_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        )
        """
    )


def set_favorite(database_path: Path, paper_id: str, *, favorite: bool) -> dict[str, Any]:
    normalized = paper_id.strip()
    if not normalized:
        raise FavoriteError("paper_id must not be empty")
    connection = sqlite3.connect(database_path, timeout=30)
    try:
        with connection:
            ensure_favorite_schema(connection)
            exists = connection.execute(
                "SELECT 1 FROM papers WHERE paper_id = ?",
                (normalized,),
            ).fetchone()
            if exists is None:
                raise FavoritePaperNotFound(
                    f"paper not found: {normalized}"
                )
            if favorite:
                connection.execute(
                    "INSERT OR IGNORE INTO favorites (paper_id, created_at) "
                    "VALUES (?, ?)",
                    (normalized, datetime.now(timezone.utc).isoformat()),
                )
            else:
                connection.execute(
                    "DELETE FROM favorites WHERE paper_id = ?",
                    (normalized,),
                )
        return {"paper_id": normalized, "is_favorite": favorite}
    finally:
        connection.close()
```

Initialize the schema at startup. Add a favorite-ID loader to search
serialization and `get_favorite_papers` ordered by `favorites.created_at DESC`.
Expose GET/PUT/DELETE routes with 404 for missing papers, 400 for validation,
and 503 for SQLite failures.

- [ ] **Step 4: Run the focused tests and verify GREEN**

Run the Step 2 command. Expected: all search/API tests pass.

- [ ] **Step 5: Commit the favorites backend**

```powershell
git add openpaper/favorites.py openpaper/settings.py openpaper/search.py openpaper/web.py tests/test_search.py
git commit -m "Add persistent paper favorites"
```

### Task 5: Favorites, Update Dots, and Expandable Discovery UI

**Files:**
- Modify: `frontend/src/types.ts`
- Modify: `frontend/src/App.tsx`
- Modify: `frontend/src/styles.css`
- Modify: `tests/test_frontend_assets.py`

- [ ] **Step 1: Write failing frontend contract tests**

Assert the source contains the `/favorites` route, `收藏`, `今日更新`,
`today_update_count`, `展开摘要`, `收起摘要`, and an accessible favorite
control. Assert the CSS contains `.venue-update-dot`, `.favorite-button`,
`.today-update-tag`, and `.favorites-page`.

- [ ] **Step 2: Run tests and build to verify RED**

```powershell
python -m pytest tests/test_frontend_assets.py -q
npm ci --prefix frontend
npm run build --prefix frontend
```

Expected: the contract test fails before implementation; the existing build
still succeeds.

- [ ] **Step 3: Extend types and implement reusable favorite control**

Add `is_favorite`, `content_updated_at`, and `updated_today` to `Paper`; add
`updated_today` and `today_update_count` to `VenueFacet`.

Implement a `FavoriteButton` that calls PUT/DELETE, disables while pending,
rolls back on failure, exposes `aria-pressed`, and reports errors. Wire its
callback so library search/random state stays consistent.

- [ ] **Step 4: Implement favorites page, venue indicators, and discovery expansion**

Route `/favorites` to `FavoritesPage`, fetch the paginated API, reuse
`PaperCard`, and remove a card locally after successful unfavorite.

Render the green dot at the venue row's upper-right with visually hidden
`今日更新 N 篇`. Render `今日更新` on updated paper cards. Add random discovery
expanded state, reset it before installing a new paper, and render the same
academic text component for preview/full text.

- [ ] **Step 5: Add responsive and accessible styling**

Style favorite controls, dot, tag, favorites empty/error states, and mobile
header behavior using existing color variables and 44px minimum interactive
targets. Do not introduce a new visual theme.

- [ ] **Step 6: Run tests and build to verify GREEN**

Run the Step 2 commands. Expected: contract tests and production build pass.

- [ ] **Step 7: Commit frontend behavior**

```powershell
git add frontend/src/types.ts frontend/src/App.tsx frontend/src/styles.css tests/test_frontend_assets.py
git commit -m "Add favorites and daily update interface"
```

### Task 6: Full Verification and Live WSL Deployment

**Files:**
- Verify all modified files.
- Preserve: live named volume `openpaper_openpaper-data`.

- [ ] **Step 1: Run complete static and test verification**

```powershell
python -m pytest -q
python -m compileall -q openpaper
npm run build --prefix frontend
git diff --check
git status --short
```

Expected: zero failures, compile/build exit 0, no whitespace errors, and only
intentional changes.

- [ ] **Step 2: Verify real NeurIPS source behavior without live bulk ingestion**

Run the current 2026 page through the adapter and assert `not_available` with
no errors. Run one known 2025 card/detail page and assert non-empty title,
authors, and official abstract.

- [ ] **Step 3: Back up the live SQLite database**

Use the existing application backup helper inside the running worker and print
the exact backup path. Confirm the backup file exists before rebuilding.

- [ ] **Step 4: Rebuild and restart the existing Compose services**

Use `compose.yaml` plus the existing live override file. Do not remove or
recreate `openpaper_openpaper-data`. Wait for `openpaper-web-1` to become
healthy and confirm `openpaper-worker-1` remains running.

- [ ] **Step 5: Verify live API and migration state**

Check `/api/health`, `/api/facets`, one search response, and an empty or current
favorites response. Inspect SQLite schema for `content_updated_at` and
`favorites`. Do not create a persistent live favorite merely for testing.
