# Favorite Folders Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extend the existing persistent single-list favorites into a default folder plus user-created single-level folders without losing current favorites.

**Architecture:** Keep stable `paper_id` as the favorite identity. Add a `favorite_folders` table and a required folder reference on each favorite; schema initialization creates the default folder and migrates legacy rows. The API exposes folder CRUD, folder-filtered listings, and folder-aware favorite mutations. The React page adds a flat folder sidebar and an inline folder picker while retaining the one-click default save behavior.

**Tech Stack:** Python 3.10+, SQLite, FastAPI, React 18, TypeScript, Vite, pytest.

---

### Task 1: Migrate the Favorite Data Model

**Files:**
- Modify: `openpaper/favorites.py`
- Test: `tests/test_search.py`

- [ ] Write failing tests for default-folder creation, legacy-row migration, folder validation, and custom-folder deletion moving papers back to the default.
- [ ] Run the focused tests and confirm they fail because the folder schema/API does not exist.
- [ ] Implement idempotent `favorite_folders` creation and migration of the existing `favorites` table, preserving `paper_id` and `created_at`.
- [ ] Implement folder listing, creation, rename, deletion, and folder-aware favorite upsert/remove helpers.
- [ ] Run the focused tests and then the existing favorites tests.
- [ ] Commit the backend data-model change.

### Task 2: Expose Folder-Aware API and Search Fields

**Files:**
- Modify: `openpaper/web.py`, `openpaper/search.py`
- Test: `tests/test_search.py`

- [ ] Write failing API tests for folder CRUD, folder-filtered pagination, default-folder PUT compatibility, explicit-folder PUT, move, and deletion fallback.
- [ ] Run the focused API tests and confirm the expected failures.
- [ ] Add `GET/POST /api/favorite-folders`, `PATCH/DELETE /api/favorite-folders/{folder_id}`, optional `folder_id` filtering on `GET /api/favorites`, and an optional JSON body on `PUT /api/favorites/{paper_id}`.
- [ ] Add current folder identity/name to serialized paper payloads and preserve `is_favorite` behavior in search, random, detail, and favorites responses.
- [ ] Run backend tests and validate invalid IDs, empty names, duplicate names, and invalid pagination.
- [ ] Commit the API change.

### Task 3: Add Folder Management and Selection UI

**Files:**
- Modify: `frontend/src/App.tsx`, `frontend/src/types.ts`, `frontend/src/styles.css`
- Test: `tests/test_frontend_assets.py`

- [ ] Write failing static asset assertions for folder endpoints, default-folder labels, folder picker controls, and management actions.
- [ ] Implement the folder sidebar, all-folders view, create/rename/delete actions, and empty states on `/favorites`.
- [ ] Implement the inline folder picker on paper cards: one-click saves go to the default folder; selecting a folder saves or moves to that folder.
- [ ] Keep optimistic favorite rollback behavior and refresh folder counts after mutations.
- [ ] Run the frontend asset tests and production build.
- [ ] Commit the UI change.

### Task 4: Full Verification and Live Migration

**Files:**
- No source changes expected.

- [ ] Run `pytest -q`, `python -m compileall -q openpaper`, `npm run build --prefix frontend`, and `git diff --check`.
- [ ] Back up the live SQLite database with the existing backup helper.
- [ ] Recreate the Docker services without removing the named volume and verify the default folder exists, legacy favorite counts are unchanged, and database integrity is `ok`.
- [ ] Verify the folder APIs and `/favorites` route without leaving test favorites or folders in the live database.
- [ ] Commit any required migration-only fix and report the final Docker health.
