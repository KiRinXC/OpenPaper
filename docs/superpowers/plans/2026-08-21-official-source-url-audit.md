# Official Source URL Audit Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task with review checkpoints.

**Goal:** Update stale conference sources, add official parsers for current CCS and ICML pages, and validate a real WSL Docker metadata refresh without losing accumulated data.

**Architecture:** Keep the existing source-neutral ingestion and identity reconciliation. Add narrowly scoped source adapters that normalize official HTML/JSON into the existing publication record shape; configure only canonical official URLs. Existing per-source error isolation remains in place.

**Tech Stack:** Python 3.10+, `html.parser`, `urllib`, SQLite, pytest, Docker Compose, WSL.

---

### Task 1: Lock the audited source contracts with failing tests

**Files:**
- Modify: `tests/test_venues.py`
- Modify: `tests/test_publications.py`
- Test target: `tests/test_venues.py`, `tests/test_publications.py`

- [ ] **Step 1: Update configuration assertions first**

Assert USENIX renders only `technical-sessions`, CCS renders the official
`program/accepted-papers.html`, and ICML renders the Schedule plus abstract
JSON URLs. Assert the new adapter names are present in the configured adapter
set.

- [ ] **Step 2: Add parser fixtures and assertions first**

Add minimal fixtures for a USENIX Technical Sessions article, a CCS accepted
papers table row with multiple authors and affiliations, and an ICML schedule
card plus abstract JSON entry. Assert titles, normalized authors, abstracts,
source IDs, and official URLs.

- [ ] **Step 3: Run the focused tests and verify RED**

Run:

```powershell
python -m pytest tests/test_venues.py tests/test_publications.py -q
```

Expected: failures for the old URLs and missing CCS/ICML adapter functions.

### Task 2: Implement the current official source adapters

**Files:**
- Modify: `config/venues.json`
- Modify: `openpaper/publications.py`
- Modify: `openpaper/venues.py` only if adapter validation needs new names
- Test: `tests/test_venues.py`, `tests/test_publications.py`

- [ ] **Step 1: Change only confirmed stale/incomplete URLs**

Configure USENIX with one URL:

```text
https://www.usenix.org/conference/usenixsecurity{year_short}/technical-sessions
```

Configure CCS with:

```text
https://www.sigsac.org/ccs/CCS{year}/program/accepted-papers.html
```

Configure ICML with the official schedule and abstract data URLs:

```text
https://icml.cc/Conferences/{year}/Schedule?type=Poster
https://icml.cc/static/virtual/data/icml-{year}-abstracts.json
```

Configure NeurIPS against its current official accepted-papers page. Its 2026
page currently reports no accepted papers, so the source may legitimately
return zero records until publication.

- [ ] **Step 2: Add the CCS HTML adapter**

Parse rows in `.accepted-papers-table`, capture the title cell and author cell,
split `<br>` author lines, parse the final parenthesized institution text into
`affiliations`, and generate a stable source ID from the normalized title when
the official page has no paper ID. Do not invent abstracts.

- [ ] **Step 3: Add the ICML schedule adapter**

Parse `maincard` poster blocks, use the numeric card ID as the source ID, map
the official poster URL, split the displayed author list, and merge the
abstract from the second configured JSON URL keyed by that ID. Records without
an abstract remain valid official metadata records.

- [ ] **Step 4: Preserve USENIX metadata and track semantics**

Keep the existing article parser and return `Technical Sessions` as its track
when the canonical URL is used. Existing `source_id` values must remain the
presentation path so prior Cycle 1 rows reconcile instead of duplicating.

- [ ] **Step 5: Run focused tests and verify GREEN**

Run the two focused test modules again and expect all tests to pass.

### Task 3: Run the complete source audit and regression suite

**Files:**
- No new production files
- Test: all `tests/`

- [ ] **Step 1: Run source-only online audit**

For every configured 2026 source, fetch and parse without writing the
production database. Record URL, status, parsed count, author count, abstract
count, and errors. Confirm USENIX includes the extra Technical Sessions
records, CCS returns records, and ICML returns records with abstracts.

- [ ] **Step 2: Run backend tests and frontend build**

```powershell
python -m pytest -q
npm run build --prefix frontend
git diff --check
```

Expected: all Python tests pass, frontend build exits 0, and no whitespace
errors are reported.

### Task 4: Refresh the WSL database safely

**Files:**
- Runtime Docker volume `openpaper_openpaper-data`
- No direct production source edits

- [ ] **Step 1: Stop only the application containers**

Run the configured Compose project from Ubuntu WSL and stop `web` and
`worker`, retaining the named volume. Do not remove the volume or run `down -v`.

- [ ] **Step 2: Create a SQLite online backup**

Write a timestamped backup to `/app/data/backups` and verify the backup file is
non-empty before synchronization.

- [ ] **Step 3: Run the real 2026 prepublication sync**

Run the updated CLI against the WSL database and config. Capture the summary,
per-venue counts, errors, and whether records were inserted or updated.

- [ ] **Step 4: Verify data and index invariants**

Check paper counts, provisional/published counts, author and abstract counts
for the updated sources, search index status, and `PRAGMA integrity_check`.

### Task 5: Rebuild, smoke test, commit, and push

**Files:**
- No additional files unless verification exposes a regression

- [ ] **Step 1: Rebuild and start Docker from WSL**

Run Compose with the existing live override, wait for `web` health, and start
`worker` only after the health condition succeeds.

- [ ] **Step 2: Smoke test the running service**

Verify port `8000`, `/api/health`, `/api/settings`, `/api/jobs`, random
discovery, favicon delivery, container status, and recent worker logs.

- [ ] **Step 3: Run fresh final verification**

Run the complete Python test suite, frontend build, `git diff --check`, API
checks, and database integrity checks after the Docker restart.

- [ ] **Step 4: Commit and push**

Commit the source configuration, adapters, tests, and plan/spec updates on the
feature branch, merge back to local `main`, rerun final checks, and push
`main` to `origin`.
