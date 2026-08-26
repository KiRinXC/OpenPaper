# Scheduled Metadata and Official Prepublication Abstracts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task with review checkpoints.

**Goal:** Make daily scheduling calendar-based at the configured local hour and recover missing abstracts from official prepublication pages before third-party APIs.

**Architecture:** Keep the worker and job tables unchanged. Change due-date evaluation to inspect only scheduled runs and derive a local-day anchor for 24-hour jobs, while preserving elapsed intervals for shorter intervals. Extend the existing official page parser with ICML virtual-page selectors and pass recovery candidate keys through the official stage before API enrichment.

**Tech Stack:** Python 3.10+, `datetime`/`zoneinfo`, `html.parser`, SQLite, pytest, Docker Compose.

---

### Task 1: Add failing scheduler contract tests

**Files:**
- Modify: `tests/test_scheduler.py`
- Test target: `tests/test_scheduler.py`

- [ ] **Step 1: Add a helper for deterministic scheduled rows**

Create a small test helper that inserts a `job_runs` row with explicit `trigger_type`, status, and UTC completion time. Keep test times fixed with an aware `local_now` and convert expected timestamps using `timezone.utc`.

- [ ] **Step 2: Add the daily calendar tests before changing production code**

Cover these cases:

```python
def test_manual_completion_does_not_postpone_next_daily_run(tmp_path):
    # scheduled success yesterday, manual success today at noon
    # local 03:00 today is still due

def test_daily_run_completed_after_anchor_is_not_due(tmp_path):
    # scheduled partial today at 04:00 suppresses another run today

def test_failed_daily_run_retries_after_six_hours(tmp_path):
    # scheduled failure today at 03:15 is not due at 08:00, due at 09:15
```

Assert `_job_is_due(..., interval_hours=24, update_hour=3)` for each boundary and assert manual rows do not change the result.

- [ ] **Step 3: Run only the new tests and verify RED**

Run:

```powershell
python -m pytest tests/test_scheduler.py -k "manual_completion or daily_run_completed or failed_daily_run" -q
```

Expected: failures because the current implementation reads manual runs and uses elapsed 24-hour timing.

### Task 2: Implement calendar-based scheduled due evaluation

**Files:**
- Modify: `openpaper/scheduler.py:537-571`
- Modify: `tests/test_scheduler.py`

- [ ] **Step 1: Query only scheduled completions**

Change the due query to filter `trigger_type = 'scheduled'`. Parse the stored UTC timestamp and convert it to the configured local timezone represented by `local_now`.

- [ ] **Step 2: Implement the 24-hour local-day rule**

For `interval_hours >= 24`, compute today’s local anchor at `update_hour`. Return false before the anchor. After the anchor, a successful or partial scheduled row whose local timestamp is on/after today’s anchor suppresses another run. A failed scheduled row becomes due six hours after its completion, except that a new day’s anchor is always due even if less than six hours have elapsed.

- [ ] **Step 3: Preserve shorter elapsed intervals and six-hour failure retry**

For intervals below 24 hours, retain the elapsed interval calculation, but base it on the latest scheduled row only. Keep the existing `min(interval_hours, 6)` behavior for failed rows.

- [ ] **Step 4: Run scheduler tests and verify GREEN**

Run:

```powershell
python -m pytest tests/test_scheduler.py -q
```

Expected: all scheduler tests pass, including existing partial/failure coverage.

### Task 3: Add failing ICML official-page parser tests

**Files:**
- Modify: `tests/test_official.py`
- Test target: `tests/test_official.py`

- [ ] **Step 1: Add a representative ICML virtual-page fixture**

Include an `<h1 class="event-title">`, an `<div class="event-organizers">`, and `<div id="abstractText"><div class="abstract-text-inner"><p>...</p></div></div>` structure matching the live ICML page.

- [ ] **Step 2: Add the parser assertion before implementation**

Assert `parse_proceedings_page` returns the exact title and normalized abstract, and `fetch_proceedings_page_record` preserves the official URL and year when the request is patched to return the fixture.

- [ ] **Step 3: Run the focused test and verify RED**

Run:

```powershell
python -m pytest tests/test_official.py -k icml -q
```

Expected: failure because `event-title` and `abstractText` are not recognized.

### Task 4: Implement official-first ICML recovery

**Files:**
- Modify: `openpaper/official.py:1112-1183, 626-717, 192-260`
- Modify: `openpaper/recovery.py:190-280`
- Modify: `tests/test_official.py`
- Modify: `tests/test_recovery.py`

- [ ] **Step 1: Extend the generic official parser selectors**

Map `event-title` to `title` and `abstractText` to `abstract`. Keep nested HTML depth handling and existing selectors unchanged. Add a fallback title extraction from the JSON-LD `name` only if no visible title selector is present.

- [ ] **Step 2: Add candidate-key filtering to direct official enrichment**

Add an optional `candidate_keys` parameter to `enrich_official_scope` and the direct-page handlers. Restrict each SQL candidate query with `dblp_key IN (...)` when provided, and pass those keys through `apply_official_records`. Existing callers without keys continue to process the full venue/year missing scope.

- [ ] **Step 3: Route ICML virtual pages through the official stage**

For ICML scopes, add a handler that selects missing candidates whose `document_url` host is `icml.cc` and path starts with `/virtual/`. Fetch those pages with `fetch_proceedings_page_record`, apply matches with source `icml`, and report `official_records`, `selected_missing`, `found`, `remaining`, status counts, and fetch errors. Run this handler before legacy PMLR recovery for historical ICML years; for 2026 it is the primary official path.

- [ ] **Step 4: Reorder recovery stages**

Move the existing `include_official` block before the DOI provider loop. After official recovery, re-check selected keys; only unresolved keys proceed to OpenAlex/Semantic Scholar and the later fallback stages. Preserve all existing report fields and error isolation.

- [ ] **Step 5: Add recovery ordering and provenance tests**

Patch official and API functions with one missing paper. Assert the official function runs first, the API function is not called after official recovery resolves the paper, and the stored `abstract_source`/`abstract_source_url` identify the official page.

- [ ] **Step 6: Run focused tests and verify GREEN**

Run:

```powershell
python -m pytest tests/test_official.py tests/test_recovery.py tests/test_scheduler.py -q
```

Expected: all focused tests pass.

### Task 5: Verify, deploy, and inspect the live schedule

**Files:**
- No additional production files unless tests expose a regression.

- [ ] **Step 1: Run the complete verification suite**

Run:

```powershell
python -m pytest -q
npm run build --prefix frontend
git diff --check
```

- [ ] **Step 2: Commit and merge the feature branch**

Commit the spec, plan, scheduler changes, official parser, recovery ordering, and tests. Merge the feature branch into local `main` without modifying the WSL database volume.

- [ ] **Step 3: Rebuild the WSL worker and web containers**

Run Compose with the existing live override. Keep `openpaper_openpaper-data`; do not run `down -v`. Verify both containers start and web is healthy on port 8000.

- [ ] **Step 4: Verify scheduling and official recovery behavior live**

Inspect `/api/jobs` and the latest `job_runs` rows. Confirm the next metadata due period is the next local 03:00 anchor, not 24 hours after the last manual run. Run a bounded abstract retry for one ICML missing candidate and verify its source is `icml` without an API attempt for that candidate.

- [ ] **Step 5: Push `main` and report evidence**

Run `git push origin main`, then report the commit, test/build results, latest scheduled run timestamps, and the official abstract recovery result.
