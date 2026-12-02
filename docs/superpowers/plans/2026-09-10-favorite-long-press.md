# Favorite Long-Press Selection Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make the shared favorite button visually identical on the home and favorites pages, with normal click saving to the default folder and long-press opening folder selection.

**Architecture:** Keep folder persistence and API contracts unchanged. Refactor the existing React `FavoriteButton` into one single-button interaction with pointer timing, a menu anchored to the control, and explicit outside/Escape dismissal. Scope the sidebar icon styles and reserve room for folder actions without changing backend behavior.

**Tech Stack:** React + TypeScript, CSS, existing FastAPI favorites API, pytest asset assertions, Docker Compose.

---

### Task 1: Lock the new interaction contract with failing asset tests

**Files:**
- Modify: `tests/test_frontend_assets.py`

- [ ] **Step 1: Add assertions for the required shared button behavior**

Extend the existing frontend asset test to require `onPointerDown`, `setPointerCapture`, `onPointerUp`, `onContextMenu`, `aria-haspopup`, `Escape`, and the existing default `PUT`/folder `folder_id` paths. Require that `compactFavorite`, `is-compact`, and `favorite-folder-trigger` are absent from the source.

- [ ] **Step 2: Run the focused test and verify it fails for the old implementation**

Run: `python -m pytest tests/test_frontend_assets.py -q`

Expected: FAIL because the old component still contains the compact prop and visible trigger and has no long-press handlers.

### Task 2: Refactor `FavoriteButton` to long-press folder selection

**Files:**
- Modify: `frontend/src/App.tsx:821-1125,1877-2200`

- [ ] **Step 1: Remove compact-page plumbing**

Remove `compactFavorite` from `FavoritesPage`/`PaperCard` and render the same `FavoriteButton` configuration everywhere.

- [ ] **Step 2: Implement pointer-based long press**

Add a 500ms timer ref and a suppression ref. On primary `pointerdown`, call `setPointerCapture`, start the timer, and on timer expiry open the folder picker and mark the upcoming click as suppressed. Clear the timer on `pointerup`, `pointercancel`, and lost capture. Keep normal keyboard click behavior unchanged.

- [ ] **Step 3: Keep default click and explicit folder move paths**

Keep `toggleFavorite` using `PUT` without a body for default-folder save and `DELETE` for removal. Keep `moveToFolder` using `PUT` with `{ folder_id }`; update the parent paper state with the API response.

- [ ] **Step 4: Add accessible dismissal and menu state**

Add a control ref and picker ref. While open, close on document pointerdown outside both refs or `Escape`; add `aria-haspopup="menu"` and `aria-expanded` to the single favorite button. Keep folder loading lazy when the picker opens.

- [ ] **Step 5: Run focused tests and build**

Run: `python -m pytest tests/test_frontend_assets.py -q`

Run: `npm run build --prefix frontend`

Expected: both pass.

### Task 3: Restore sidebar icon sizing and folder-row layout

**Files:**
- Modify: `frontend/src/styles.css:1157-1267,1483-1547,2320-2338`

- [ ] **Step 1: Scope the filter drawer icon rule**

Change the later global `.icon-button` rule to `.filter-drawer .icon-button`, so it cannot override the sidebar’s 34px icon button.

- [ ] **Step 2: Reserve folder-row action space**

Make each custom folder row reserve a right-side action column, keep the count visible, and remove the opaque action strip that currently covers the row. Preserve keyboard focus visibility and the existing destructive hover color.

- [ ] **Step 3: Style the anchored menu without a split trigger**

Make `.favorite-control` the positioning context, retain the existing menu surface, and add a visible `:focus-visible` style to the single button. Delete compact and split-trigger selectors.

- [ ] **Step 4: Re-run focused tests and build**

Run: `python -m pytest tests/test_frontend_assets.py -q`

Run: `npm run build --prefix frontend`

Expected: both pass.

### Task 4: Full verification and Docker rollout

**Files:**
- No source changes expected.

- [ ] **Step 1: Run the complete test suite**

Run: `python -m pytest -q`

Expected: all tests pass; only the existing Starlette/httpx deprecation warning may remain.

- [ ] **Step 2: Run static checks**

Run: `python -m compileall -q openpaper` and `git diff --check`.

- [ ] **Step 3: Rebuild and restart WSL Docker services**

Run: `wsl.exe docker compose build` followed by `wsl.exe docker compose up -d --no-build`.

- [ ] **Step 4: Verify runtime behavior**

Run `wsl.exe docker compose ps` and request `http://127.0.0.1:18000/api/health`; confirm `web` is healthy, `worker` is running, and the served HTML references the newly built frontend assets.
