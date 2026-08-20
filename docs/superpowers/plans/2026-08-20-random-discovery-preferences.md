# Random Discovery Preferences Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add independently weighted venue and year preferences to the home page's random discovery feature without changing search, collection, or provisional-paper behavior.

**Architecture:** Extend the existing SQLite settings tables in place, validate and persist preferences through the existing settings API, and replace the full-table random sort with a two-stage venue/year weighted choice in `openpaper.search`. The existing React settings page owns the unsaved slider draft and sends the full venue-weight map with its normal revision-protected save request.

**Tech Stack:** Python 3.10+, SQLite, FastAPI, pytest, React 18, TypeScript, Vite, CSS

---

## File Structure

- Modify `openpaper/settings.py`: idempotent preference columns, validation, serialization, and atomic persistence.
- Modify `openpaper/search.py`: pure weighting helpers and preference-aware random selection.
- Modify `openpaper/web.py`: refine the empty-recommendation HTTP 404 detail.
- Modify `tests/test_search.py`: migration, validation, weighted selection, provisional, and API coverage.
- Modify `frontend/src/types.ts`: add year bias and venue weight response fields.
- Modify `frontend/src/App.tsx`: add draft update/reset handlers, payload fields, and the approved controls.
- Modify `frontend/src/styles.css`: responsive, stable slider layout matching the existing settings page.
- Create no new runtime module: the behavior belongs to existing settings and search ownership boundaries.

### Task 1: Migrate And Serialize Recommendation Defaults

**Files:**
- Modify: `tests/test_search.py:424`
- Modify: `openpaper/settings.py:28-195`

- [ ] **Step 1: Write the failing legacy-schema migration test**

Add a helper and test near the existing settings tests in `tests/test_search.py`:

```python
def _create_legacy_settings_schema(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE system_settings (
            settings_id INTEGER PRIMARY KEY CHECK (settings_id = 1),
            data_start_year INTEGER NOT NULL,
            data_end_mode TEXT NOT NULL,
            data_end_year INTEGER,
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
        CREATE TABLE source_settings (
            source_id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            publication_type TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO system_settings (
            settings_id, data_start_year, data_end_mode, data_end_year,
            updated_at
        ) VALUES (1, 2020, 'current', NULL, '2026-01-01T00:00:00+00:00');
        INSERT INTO source_settings (
            source_id, enabled, publication_type, updated_at
        ) VALUES ('CCS', 1, 'conference', '2026-01-01T00:00:00+00:00');
        """
    )
    connection.commit()
    connection.close()


def test_recommendation_defaults_migrate_legacy_settings(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _create_legacy_settings_schema(database)

    first = get_system_settings(database, Path("config/venues.json"))
    second = get_system_settings(database, Path("config/venues.json"))

    connection = sqlite3.connect(database)
    system_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(system_settings)")
    }
    source_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(source_settings)")
    }
    connection.close()
    assert first["settings"]["recommendation_year_bias"] == 0.5
    assert all(source["recommendation_weight"] == 1.0 for source in first["sources"])
    assert second == first
    assert "recommendation_year_bias" in system_columns
    assert "recommendation_weight" in source_columns
```

- [ ] **Step 2: Run the migration test and verify it fails**

Run:

```powershell
python -m pytest tests/test_search.py::test_recommendation_defaults_migrate_legacy_settings -q
```

Expected: FAIL because the serialized settings and sources do not contain the new preference fields.

- [ ] **Step 3: Implement the idempotent migration and serialization**

In `ensure_system_schema`, include both columns for new tables and add missing columns after `CREATE TABLE IF NOT EXISTS`:

```python
recommendation_year_bias REAL NOT NULL DEFAULT 0.5
```

```python
recommendation_weight REAL NOT NULL DEFAULT 1.0
```

Use the existing table-info pattern:

```python
system_columns = {
    row[1]
    for row in connection.execute("PRAGMA table_info(system_settings)")
}
if "recommendation_year_bias" not in system_columns:
    connection.execute(
        """
        ALTER TABLE system_settings
        ADD COLUMN recommendation_year_bias REAL NOT NULL DEFAULT 0.5
        """
    )
source_columns = {
    row[1]
    for row in connection.execute("PRAGMA table_info(source_settings)")
}
if "recommendation_weight" not in source_columns:
    connection.execute(
        """
        ALTER TABLE source_settings
        ADD COLUMN recommendation_weight REAL NOT NULL DEFAULT 1.0
        """
    )
```

Read both `enabled` and `recommendation_weight` into a per-source mapping. Extend `_serialize_settings` and `_serialize_source` with validated floats:

```python
"recommendation_year_bias": _validate_preference_value(
    row["recommendation_year_bias"],
    field="recommendation_year_bias",
),
```

```python
"recommendation_weight": _validate_preference_value(
    recommendation_weight,
    field=f"recommendation weight for {source.acronym}",
),
```

- [ ] **Step 4: Run the migration test and existing settings tests**

Run:

```powershell
python -m pytest tests/test_search.py::test_recommendation_defaults_migrate_legacy_settings tests/test_search.py::test_settings_canonicalize_mixed_case_source_ids -q
```

Expected: `2 passed`.

- [ ] **Step 5: Commit the migration**

```powershell
git add openpaper/settings.py tests/test_search.py
git commit -m "feat: migrate recommendation preferences"
```

### Task 2: Validate And Persist Preference Updates

**Files:**
- Modify: `tests/test_search.py:455`
- Modify: `openpaper/settings.py:198-356, 684-783`

- [ ] **Step 1: Write failing round-trip and validation tests**

Add tests that build a complete map from the settings response:

```python
def _recommendation_weights(settings: dict[str, Any], value: float) -> dict[str, float]:
    return {source["id"]: value for source in settings["sources"]}


def test_recommendation_preferences_round_trip(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    weights = _recommendation_weights(current, 1.0)
    weights["NeurIPS"] = 0.2
    weights["USENIX Security"] = 0.0

    updated = update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "recommendation_year_bias": 0.8,
            "recommendation_weights": weights,
        },
    )

    by_id = {source["id"]: source for source in updated["sources"]}
    assert updated["settings"]["recommendation_year_bias"] == 0.8
    assert by_id["NeurIPS"]["recommendation_weight"] == 0.2
    assert by_id["USENIX Security"]["recommendation_weight"] == 0.0
    assert by_id["USENIX Security"]["enabled"] is True


@pytest.mark.parametrize("value", [-0.1, 1.1, 0.25, float("inf"), float("nan"), True])
def test_recommendation_year_bias_is_validated(
    tmp_path: Path,
    value: Any,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    with pytest.raises(SettingsError, match="recommendation_year_bias"):
        update_system_settings(
            database,
            config,
            {
                "revision": current["settings"]["revision"],
                "recommendation_year_bias": value,
            },
        )


def test_recommendation_weights_require_complete_nonzero_enabled_map(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    incomplete = _recommendation_weights(current, 1.0)
    incomplete.pop("CCS")
    with pytest.raises(SettingsError, match="every configured source"):
        update_system_settings(
            database,
            config,
            {"recommendation_weights": incomplete},
        )
    with pytest.raises(SettingsError, match="recommendation weight"):
        update_system_settings(
            database,
            config,
            {
                "enabled_sources": ["CCS"],
                "recommendation_weights": _recommendation_weights(current, 0.0),
            },
        )
```

Import `Any` and `SettingsError` in the test module.

- [ ] **Step 2: Run the new tests and verify they fail**

Run:

```powershell
python -m pytest tests/test_search.py -k "recommendation_preferences or recommendation_year_bias or recommendation_weights" -q
```

Expected: FAIL because update validation and persistence are not implemented.

- [ ] **Step 3: Implement numeric validation and complete-map parsing**

Add `math` to `openpaper/settings.py` and implement:

```python
def _validate_preference_value(value: Any, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{field} must be a number")
    normalized = float(value)
    if not math.isfinite(normalized) or not 0.0 <= normalized <= 1.0:
        raise SettingsError(f"{field} must be between 0.0 and 1.0")
    if not math.isclose(normalized * 10, round(normalized * 10), abs_tol=1e-9):
        raise SettingsError(f"{field} must use increments of 0.1")
    return round(normalized, 1)
```

Parse `recommendation_weights` only when present. Require a dictionary, reject
unknown keys and keys that collide after acronym canonicalization, require the
canonical key set to equal `catalog_ids`, and validate every value. When the
field is omitted, preserve weights from `current["sources"]`.

- [ ] **Step 4: Extend the atomic update**

Add `recommendation_year_bias = ?` to the revision-protected system update.
Update every source row in the existing `executemany` call:

```sql
UPDATE source_settings
SET enabled = ?, recommendation_weight = ?, updated_at = ?
WHERE source_id = ?
```

Before opening the transaction, assert:

```python
if not any(recommendation_weights[source_id] > 0 for source_id in selected_ids):
    raise SettingsError(
        "at least one enabled source must have a recommendation weight above 0"
    )
```

- [ ] **Step 5: Run settings tests**

Run:

```powershell
python -m pytest tests/test_search.py -k "settings or recommendation" -q
```

Expected: all selected tests pass.

- [ ] **Step 6: Commit settings persistence**

```powershell
git add openpaper/settings.py tests/test_search.py
git commit -m "feat: persist recommendation preferences"
```

### Task 3: Implement Two-Stage Weighted Random Discovery

**Files:**
- Modify: `tests/test_search.py:424-454`
- Modify: `openpaper/search.py:1-20, 474-540`

- [ ] **Step 1: Write failing pure weighting tests**

Import `_year_weight` and `_weighted_choice` from `openpaper.search`, then add:

```python
class StubRandom:
    def __init__(self, values: list[float], offset: int = 0) -> None:
        self.values = iter(values)
        self.offset = offset

    def random(self) -> float:
        return next(self.values)

    def randrange(self, stop: int) -> int:
        assert 0 <= self.offset < stop
        return self.offset


def test_year_weight_has_neutral_and_sixteen_to_one_endpoints() -> None:
    assert _year_weight(2020, minimum_year=2020, maximum_year=2026, bias=0.5) == 1.0
    newest = _year_weight(2026, minimum_year=2020, maximum_year=2026, bias=1.0)
    oldest = _year_weight(2020, minimum_year=2020, maximum_year=2026, bias=1.0)
    assert newest / oldest == pytest.approx(16.0)
    assert _year_weight(2020, minimum_year=2026, maximum_year=2026, bias=1.0) == 1.0


def test_weighted_choice_honors_boundaries_and_zero_weights() -> None:
    items = [("small", 0.0), ("first", 0.2), ("second", 0.8)]
    assert _weighted_choice(items, StubRandom([0.0])) == "first"
    assert _weighted_choice(items, StubRandom([0.999])) == "second"
```

- [ ] **Step 2: Run the helper tests and verify they fail**

Run:

```powershell
python -m pytest tests/test_search.py -k "year_weight or weighted_choice" -q
```

Expected: collection error because the helpers do not exist.

- [ ] **Step 3: Implement the pure helpers**

Add `math` and `random` imports and implement:

```python
def _year_weight(
    year: int,
    *,
    minimum_year: int,
    maximum_year: int,
    bias: float,
) -> float:
    if minimum_year == maximum_year:
        return 1.0
    position = (year - minimum_year) / (maximum_year - minimum_year)
    return 4.0 ** ((2.0 * bias - 1.0) * (2.0 * position - 1.0))


def _weighted_choice(items: Sequence[tuple[Any, float]], rng: Any) -> Any:
    eligible = [(item, weight) for item, weight in items if weight > 0]
    total = math.fsum(weight for _, weight in eligible)
    if not eligible or total <= 0:
        raise SearchError("no positive recommendation weights are available")
    target = rng.random() * total
    cumulative = 0.0
    for item, weight in eligible:
        cumulative += weight
        if target < cumulative:
            return item
    return eligible[-1][0]
```

- [ ] **Step 4: Write failing end-to-end selection tests**

Add a current-year provisional record and deterministic venue/year assertions:

```python
def _add_provisional_ccs_paper(database: Path) -> None:
    connection = sqlite3.connect(database)
    with connection:
        connection.execute(
            """
            INSERT INTO papers (
                dblp_key, paper_id, title, venue, venue_name, area, tier,
                year, publication_year, event_year, dblp_url, abstract,
                abstract_source, metadata_source, updated_at,
                abstract_status, author_names, is_in_scope, scope_reason,
                publication_status
            ) VALUES (
                'local/op_recent_ccs', 'op_recent_ccs',
                'A Current Provisional Security Paper', 'CCS',
                'ACM Conference on Computer and Communications Security',
                'security', 'top', 2026, 2026, 2026, '',
                'A current official abstract.', 'ccs_prepublication',
                'ccs_prepublication', '2026-08-20T00:00:00+00:00',
                'found', 'Recent Author', 1, 'main_proceedings',
                'provisional'
            )
            """
        )


def test_random_paper_uses_venue_weights_independent_of_counts(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    weights = _recommendation_weights(current, 0.0)
    weights["CCS"] = 1.0
    weights["ICML"] = 1.0
    update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "data_start_year": 2023,
            "data_end_mode": "fixed",
            "data_end_year": 2024,
            "enabled_sources": ["CCS", "ICML"],
            "recommendation_weights": weights,
        },
    )

    paper = get_random_paper(database, rng=StubRandom([0.75, 0.0]))

    assert paper is not None
    assert paper["venue"] == "ICML"


def test_recent_bias_includes_current_year_provisional_paper(
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    ensure_search_schema(database)
    config = Path("config/venues.json")
    current = get_system_settings(database, config)
    _add_provisional_ccs_paper(database)
    weights = _recommendation_weights(current, 0.0)
    weights["CCS"] = 1.0
    update_system_settings(
        database,
        config,
        {
            "revision": current["settings"]["revision"],
            "data_start_year": 2024,
            "data_end_mode": "fixed",
            "data_end_year": 2026,
            "enabled_sources": ["CCS"],
            "recommendation_year_bias": 1.0,
            "recommendation_weights": weights,
        },
    )

    paper = get_random_paper(
        database,
        rng=StubRandom([0.0, 0.999], offset=0),
    )

    assert paper is not None
    assert paper["year"] == 2026
    assert paper["publication_status"] == "provisional"
```

- [ ] **Step 5: Replace `ORDER BY RANDOM()` with grouped selection**

Change the signature to:

```python
def get_random_paper(
    database_path: Path,
    *,
    rng: Any | None = None,
) -> dict[str, Any] | None:
```

Use `rng = rng or random.SystemRandom()`. Query eligible counts grouped by
`p.venue, p.year` using the current active-scope and abstract filters. Read
`recommendation_year_bias` and enabled source weights when the columns exist;
fall back to `0.5` and `1.0` for databases without the settings schema.

Select the venue from unique eligible venues using only its stored weight.
Select a year with:

```python
year_weight = candidate_count * _year_weight(
    year,
    minimum_year=minimum_year,
    maximum_year=maximum_year,
    bias=year_bias,
)
```

Choose `offset = rng.randrange(candidate_count)` and fetch one eligible row
with `p.venue = ?`, `p.year = ?`, `ORDER BY p.rowid`, `LIMIT 1 OFFSET ?`.
Keep affiliation loading and `_serialize_paper` unchanged.

- [ ] **Step 6: Run random-selection tests**

Run:

```powershell
python -m pytest tests/test_search.py -k "random or year_weight or weighted_choice or recommendation" -q
```

Expected: all selected tests pass.

- [ ] **Step 7: Commit the recommendation algorithm**

```powershell
git add openpaper/search.py tests/test_search.py
git commit -m "feat: weight random paper discovery"
```

### Task 4: Complete The Settings And Random API Contract

**Files:**
- Modify: `tests/test_search.py:622-670`
- Modify: `openpaper/web.py:64-77`

- [ ] **Step 1: Extend the API integration test**

In `test_local_web_api`, assert the GET fields, perform a revision-protected
PUT with a complete source map, and assert the returned values:

```python
settings_payload = settings.json()
assert settings_payload["settings"]["recommendation_year_bias"] == 0.5
assert all(
    source["recommendation_weight"] == 1.0
    for source in settings_payload["sources"]
)
weights = {
    source["id"]: 1.0
    for source in settings_payload["sources"]
}
weights["CCS"] = 0.4
saved = client.put(
    "/api/settings",
    json={
        "revision": settings_payload["settings"]["revision"],
        "recommendation_year_bias": 0.9,
        "recommendation_weights": weights,
    },
)
assert saved.status_code == 200
assert saved.json()["settings"]["recommendation_year_bias"] == 0.9
```

Add explicit error-contract coverage:

```python
def test_recommendation_api_validation_and_empty_result(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    database = tmp_path / "papers.sqlite3"
    _create_database(database)
    _populate_author_tables(database)
    ensure_search_schema(database)
    client = TestClient(
        create_app(
            database_path=database,
            frontend_path=tmp_path / "frontend",
        )
    )
    settings = client.get("/api/settings").json()
    zero_weights = {
        source["id"]: 0.0
        for source in settings["sources"]
    }

    rejected = client.put(
        "/api/settings",
        json={
            "revision": settings["settings"]["revision"],
            "recommendation_weights": zero_weights,
        },
    )
    assert rejected.status_code == 400

    connection = sqlite3.connect(database)
    with connection:
        connection.execute("UPDATE papers SET abstract_status = 'pending'")
    connection.close()
    empty = client.get("/api/papers/random")
    assert empty.status_code == 404
    assert empty.json()["detail"] == (
        "no paper matches the recommendation settings"
    )
```

- [ ] **Step 2: Run the API test and verify the new empty detail fails**

Run in the project environment if FastAPI is installed; otherwise use the
runtime image method already verified during review:

```powershell
python -m pytest tests/test_search.py::test_local_web_api -q
```

Expected before the route edit: preference GET/PUT assertions pass after Tasks
1-3, while the refined empty-detail assertion fails.

- [ ] **Step 3: Refine the random endpoint error detail**

In `openpaper/web.py`, replace the current empty detail with:

```python
detail="no paper matches the recommendation settings",
```

- [ ] **Step 4: Run the API integration test**

Run the same command. Expected: PASS.

- [ ] **Step 5: Commit the API contract**

```powershell
git add openpaper/web.py tests/test_search.py
git commit -m "test: cover recommendation settings api"
```

### Task 5: Build The Approved Settings Controls

**Files:**
- Modify: `frontend/src/types.ts:108-130`
- Modify: `frontend/src/App.tsx:1-50, 731-1120`
- Modify: `frontend/src/styles.css:1285-1605, 1859-2120`

- [ ] **Step 1: Extend frontend response types**

Add to `SourceSetting`:

```typescript
recommendation_weight: number;
```

Add to `SystemSettings`:

```typescript
recommendation_year_bias: number;
```

- [ ] **Step 2: Compile to expose missing UI integration**

Run:

```powershell
npm --prefix frontend run build
```

Expected: existing UI still compiles, demonstrating that the type additions
are backward-compatible before the controls are added.

- [ ] **Step 3: Add draft handlers and save payload**

In `SettingsPage`, implement:

```typescript
function setRecommendationWeight(sourceId: string, value: number) {
  setSources((current) =>
    current.map((source) =>
      source.id === sourceId
        ? { ...source, recommendation_weight: value }
        : source,
    ),
  );
  setMessage(null);
}

function resetRecommendationPreferences() {
  setSetting("recommendation_year_bias", 0.5);
  setSources((current) =>
    current.map((source) => ({
      ...source,
      recommendation_weight: 1.0,
    })),
  );
}
```

Add the complete map to the PUT body:

```typescript
recommendation_weights: Object.fromEntries(
  sources.map((source) => [source.id, source.recommendation_weight]),
),
```

- [ ] **Step 4: Add the approved controls after venue scope**

Use the existing `SlidersHorizontal` and `RotateCcw` icons. Add this section
immediately after the venue scope section:

```tsx
<section
  className="settings-card recommendation-settings"
  aria-labelledby="recommendation-title"
>
  <div className="settings-card-heading recommendation-heading">
    <SlidersHorizontal size={21} aria-hidden="true" />
    <div>
      <h2 id="recommendation-title">随机发现偏好</h2>
      <p>仅影响首页“随机发现”；预收录论文按最新文章参与推荐。</p>
    </div>
    <button
      className="recommendation-reset"
      type="button"
      onClick={resetRecommendationPreferences}
    >
      <RotateCcw size={14} aria-hidden="true" />
      恢复默认
    </button>
  </div>
  <div className="recommendation-year">
    <div>
      <strong>年份偏好</strong>
      <small>0.0 偏旧 · 0.5 均衡 · 1.0 偏新</small>
    </div>
    <div className="recommendation-slider">
      <input
        aria-label="年份偏好"
        type="range"
        min="0"
        max="1"
        step="0.1"
        value={draft.recommendation_year_bias}
        onChange={(event) =>
          setSetting(
            "recommendation_year_bias",
            Number(event.target.value),
          )
        }
      />
      <div className="recommendation-scale" aria-hidden="true">
        <span>老论文</span>
        <span>均衡</span>
        <span>新论文</span>
      </div>
    </div>
    <output className="recommendation-year-value">
      {draft.recommendation_year_bias.toFixed(1)} ·{" "}
      {yearPreferenceLabel(draft.recommendation_year_bias)}
    </output>
  </div>
  <div className="recommendation-source-groups">
    {Object.entries(groupedSources).map(([area, areaSources]) => (
      <fieldset key={area}>
        <legend>{AREA_LABELS[area] ?? area}</legend>
        {areaSources.map((source) => (
          <label className="recommendation-source-row" key={source.id}>
            <span>
              <strong>{source.id}</strong>
              <small>{formatNumber(source.paper_count)} 篇</small>
            </span>
            <input
              aria-label={`${source.id} 推荐权重`}
              type="range"
              min="0"
              max="1"
              step="0.1"
              value={source.recommendation_weight}
              onChange={(event) =>
                setRecommendationWeight(
                  source.id,
                  Number(event.target.value),
                )
              }
            />
            <output className="recommendation-value">
              {source.recommendation_weight === 0
                ? "不推荐"
                : source.recommendation_weight.toFixed(1)}
            </output>
          </label>
        ))}
      </fieldset>
    ))}
  </div>
</section>
```

Add the display helper outside `SettingsPage`:

```typescript
function yearPreferenceLabel(value: number) {
  if (value < 0.5) return "偏旧";
  if (value > 0.5) return "偏新";
  return "均衡";
}
```

- [ ] **Step 5: Add stable responsive styling**

Add the following focused styles near the existing settings styles:

```css
.recommendation-heading {
  align-items: flex-start;
}

.recommendation-heading > div {
  min-width: 0;
  flex: 1;
}

.recommendation-reset {
  display: inline-flex;
  min-height: 36px;
  padding: 0 9px;
  align-items: center;
  gap: 6px;
  border: 0;
  background: transparent;
  color: var(--accent-text);
  font-size: 12px;
  font-weight: 750;
}

.recommendation-year {
  display: grid;
  padding: 17px 0 21px;
  align-items: center;
  grid-template-columns: 150px minmax(220px, 1fr) 106px;
  gap: 20px;
  border-block: 1px solid var(--border);
}

.recommendation-year > div:first-child,
.recommendation-source-row > span {
  display: grid;
  min-width: 0;
  gap: 3px;
}

.recommendation-year strong,
.recommendation-source-row strong {
  font-size: 13px;
}

.recommendation-year small,
.recommendation-source-row small {
  color: var(--text-soft);
  font-size: 11px;
}

.recommendation-slider {
  min-width: 0;
}

.recommendation-slider input,
.recommendation-source-row input {
  width: 100%;
  height: 22px;
  margin: 0;
  accent-color: var(--accent);
}

.recommendation-scale {
  display: flex;
  margin-top: 2px;
  justify-content: space-between;
  color: var(--text-faint);
  font-size: 10px;
}

.recommendation-year-value,
.recommendation-value {
  display: inline-grid;
  min-height: 28px;
  place-items: center;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface-strong);
  color: var(--text);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.recommendation-source-groups {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

.recommendation-source-groups fieldset {
  min-width: 0;
  margin: 0;
  padding: 20px 20px 0;
  border: 0;
  border-right: 1px solid var(--border);
}

.recommendation-source-groups fieldset:first-child {
  padding-left: 0;
}

.recommendation-source-groups fieldset:last-child {
  padding-right: 0;
  border-right: 0;
}

.recommendation-source-groups legend {
  margin-bottom: 9px;
  color: var(--text-soft);
  font-size: 11px;
  font-weight: 800;
}

.recommendation-source-row {
  display: grid;
  min-height: 48px;
  align-items: center;
  grid-template-columns: minmax(82px, 1fr) minmax(90px, 1.25fr) 52px;
  gap: 9px;
  border-top: 1px solid var(--border);
}

.recommendation-source-row:first-of-type {
  border-top: 0;
}

.recommendation-value {
  width: 52px;
  overflow: hidden;
  text-overflow: ellipsis;
}
```

Inside the existing `@media (max-width: 840px)` block add:

```css
.recommendation-source-groups {
  grid-template-columns: 1fr;
}

.recommendation-source-groups fieldset,
.recommendation-source-groups fieldset:first-child,
.recommendation-source-groups fieldset:last-child {
  padding: 18px 0 0;
  border-right: 0;
}
```

Inside `@media (max-width: 620px)` add:

```css
.recommendation-heading {
  flex-wrap: wrap;
}

.recommendation-reset {
  margin-left: 30px;
}

.recommendation-year {
  grid-template-columns: 1fr;
  gap: 11px;
}

.recommendation-year-value {
  width: 106px;
  justify-self: start;
}
```

- [ ] **Step 6: Build the frontend**

Run:

```powershell
npm --prefix frontend run build
```

Expected: TypeScript and Vite build succeed with no overflow or missing-field
errors.

- [ ] **Step 7: Commit the settings UI**

```powershell
git add frontend/src/types.ts frontend/src/App.tsx frontend/src/styles.css
git commit -m "feat: add recommendation preference controls"
```

### Task 6: Verify Against Tests And The Migrated Runtime Snapshot

**Files:**
- Modify only if verification reveals a scoped defect in the files above.

- [ ] **Step 1: Run the complete backend suite**

```powershell
python -m pytest -q
```

Expected: all tests pass when declared dependencies are installed. If the
Windows Python environment still lacks FastAPI, run all non-Web tests there
and execute `test_local_web_api` inside an environment containing
`requirements.txt` dependencies; record both results.

- [ ] **Step 2: Run the production frontend build again**

```powershell
npm --prefix frontend run build
```

Expected: build succeeds.

- [ ] **Step 3: Create a disposable runtime snapshot**

Use SQLite's backup API, not a raw copy of an open database:

```powershell
$source = 'data\papers\openpaper.sqlite3'
$target = Join-Path $env:TEMP 'openpaper-recommendation-verification.sqlite3'
python -c "import sqlite3; s=sqlite3.connect(r'$source'); d=sqlite3.connect(r'$target'); s.backup(d); d.close(); s.close()"
```

Expected: the target exists and the source remains unchanged.

- [ ] **Step 4: Run migration and random smoke checks on the disposable copy**

```powershell
python -c "from pathlib import Path; from openpaper.settings import get_system_settings; from openpaper.search import get_random_paper; p=Path(r'$target'); s=get_system_settings(p, Path('config/venues.json')); r=get_random_paper(p); print(s['settings']['recommendation_year_bias'], len(s['sources']), r['venue'], r['year'], r['publication_status'])"
```

Expected: `0.5`, `12`, and one valid paper summary. Run `PRAGMA quick_check`
against the disposable database and expect `ok`.

- [ ] **Step 5: Check repository hygiene**

```powershell
git diff --check
git status --short --branch
git check-ignore -v data/papers/openpaper.sqlite3 frontend/dist/index.html
```

Expected: no whitespace errors; runtime data and frontend build output remain
ignored; only intentional source or documentation commits are present.

- [ ] **Step 6: Record final verification without modifying the live volume**

Do not run `docker compose down -v`, replace the named volume, or copy the
disposable database into the volume. The deployed containers remain stopped
until deployment is explicitly requested.
