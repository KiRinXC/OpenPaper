# OpenPaper

OpenPaper is a private, searchable paper library for selected AI, security,
and computer architecture conferences and journals. DBLP supplies the
canonical paper list; Semantic Scholar, OpenAlex, official proceedings,
publisher pages, and arXiv enrich abstracts and paper-level affiliations.

## Run the local search interface

The interface is a local, single-user research tool. It provides separate
keyword and author search modes plus an exact year and one or more publication
source filters. Keyword search covers titles and abstracts. Author search
treats the input as one name: a base name such as `Tong Sun` includes DBLP's
numbered identities, while `Tong Sun 0006` keeps that disambiguation suffix in
the match. There is no account or login system.

The home page shows a different in-scope paper with an abstract on every
refresh. The header reports the exact `已有摘要 / 总论文数` count. Open
`/settings` to select the active year range and conferences or journals,
configure automatic refresh intervals, and queue an immediate update. On the
first visit of each calendar day, a compact reminder reports whether the
latest metadata, missing-abstract, and author-affiliation jobs produced new
data. The reminder uses the configured timezone and is remembered in that
browser's local storage.

Install the Python and frontend dependencies once:

```powershell
python -m pip install -r requirements.txt
npm --prefix frontend install
```

Build the frontend and create the SQLite FTS5 index:

```powershell
npm --prefix frontend run build
python -m openpaper build-search-index --rebuild
```

Start the local application:

```powershell
python -m openpaper serve
```

Then open <http://127.0.0.1:8000>. The server only binds to
`127.0.0.1` by default, so it is not exposed to other computers.

For frontend development, keep the API running in one terminal and start the
Vite development server in another:

```powershell
npm --prefix frontend run dev
```

Open <http://127.0.0.1:5173> for live frontend updates. The production server
serves the static build from `frontend/dist`. Once the search index exists,
database insert, update, and delete triggers keep it synchronized; use
`--rebuild` after replacing the database or when a full consistency refresh is
needed.

The main API endpoints are:

- `GET /api/facets`: available years, sources, and exact coverage counts
- `GET /api/search`: `mode=keyword|author`, query `q`, `year`, repeated
  `venue`, and pagination
- `GET /api/papers/random`: one random in-scope paper with an abstract
- `GET /api/papers/{dblp_key}`: one in-scope paper
- `GET` and `PUT /api/settings`: read or update the active data scope and
  scheduler settings
- `GET /api/jobs`: recent and queued background jobs
- `GET /api/daily-update`: today's concise outcome for the three automatic
  update jobs
- `POST /api/jobs/{job_type}`: queue `metadata_sync`, `abstract_retry`, or
  `affiliation_sync`

## Publication source configuration

The source of truth is [`config/venues.json`](config/venues.json). It currently
contains 12 venues:

- AI/ML core: NeurIPS, ICML, ICLR
- AI extension: AAAI
- Security: S&P, CCS, USENIX Security, NDSS
- Architecture: ISCA, MICRO, HPCA, ASPLOS

`dblp_slug` is explicit because some acronyms do not map mechanically to DBLP.
For example, NeurIPS uses `nips`, S&P uses `sp`, and USENIX Security uses
`uss`. Existing schema-version-1 entries default to a conference. A journal
entry uses schema version 2 and adds:

```json
{
  "acronym": "TDSC",
  "name": "IEEE Transactions on Dependable and Secure Computing",
  "area": "security",
  "tier": "core",
  "publication_type": "journal",
  "dblp_stream_type": "journals",
  "dblp_slug": "tdsc"
}
```

The metadata and author queries automatically use DBLP `Article` records and
publication year for journals, and `Inproceedings` records and event year for
conferences. After adding a source, restart the web and worker services; it
will appear in Settings and the metadata worker will backfill every missing
configured year.

Generate the canonical DBLP stream and browse links:

```powershell
python -m openpaper generate-dblp-links
```

The command validates the configuration and atomically writes
[`data/dblp_venues.json`](data/dblp_venues.json).

Custom paths are supported:

```powershell
python -m openpaper generate-dblp-links `
  --config config/venues.json `
  --output data/dblp_venues.json
```

## Build the title dataset

DBLP is used as the canonical paper-list source. Fetch all currently indexed
conference papers from 2020 through the current year:

```powershell
python -m openpaper fetch-dblp-papers
```

The command writes:

- `data/papers/by_year/<year>.jsonl`: restart-friendly yearly partitions
- `data/papers/dblp_papers_2020_<year>.jsonl`: combined dataset
- `data/papers/openpaper.sqlite3`: queryable dataset with nullable abstract
  columns reserved for the second collection phase
- `data/papers/dblp_papers_2020_<year>.summary.json`: counts and metadata
  completeness

Each paper contains its title, DBLP key, venue and research area, publication
and event years, DOI, DBLP/TOC/document URLs, and empty `abstract` fields.
The requested range and yearly partitions use DBLP's conference event year;
the potentially different publication year remains available as metadata.
Re-running the DBLP import updates bibliographic metadata in SQLite while
preserving any abstracts already added there.

DBLP venue streams sometimes include colocated workshops or associated
proceedings. The `main_toc_patterns` entries in the venue configuration mark
canonical main-conference records with `is_in_scope=1`; associated records are
kept for audit with `scope_reason=associated_proceedings` but are excluded from
the default dataset. Title-based classification also retains but excludes
clearly non-research proceedings content: front matter and chair messages,
workshop overview notices, keynotes, tutorials, doctoral-symposium overviews,
and explicitly labelled abstract reprints. Posters, demos, and student
abstracts remain included because they contain original research content.
Preview and then apply classification to an existing database after changing
these rules:

```powershell
python -m openpaper classify-scope --dry-run
python -m openpaper classify-scope
```

The command writes `data/papers/scope_classification.summary.json` with
aggregate and per-source counts. Workshop-overview detection uses structural
event-title patterns across every configured conference rather than a
venue-specific allow or deny list; a research title that merely discusses a
workshop remains in scope.

Choose a fixed range when reproducibility matters:

```powershell
python -m openpaper fetch-dblp-papers `
  --from-year 2020 `
  --to-year 2026 `
  --output-dir data/papers
```

DBLP is updated continuously. The current year's partition is therefore a
snapshot and can be incomplete, especially for conferences whose proceedings
have not yet been published.

Fetch ordered authors, DBLP person identifiers, and available ORCIDs:

```powershell
python -m openpaper fetch-dblp-authors `
  --from-year 2020 `
  --to-year 2026
```

Authors are stored relationally in `authors` and `paper_authors`, and also as
an ordered `authors_json` projection on each paper for fast export and future
frontend search.

## Enrich paper-level affiliations

Fetch author affiliations attached to each paper's OpenAlex authorship record:

```powershell
python -m openpaper fetch-affiliations `
  --from-year 2020 `
  --to-year 2026 `
  --workers 4
```

Use `--venue CCS`, `--limit 100`, or both for a pilot run. The command only
processes unresolved DOI papers by default; `--refresh` retries records that
already have a terminal affiliation status.

Affiliations are stored at the paper-author level rather than directly on the
author because researchers can change institutions over time:

- `institutions`: normalized institution name, OpenAlex ID, ROR, country, and
  institution type;
- `paper_author_affiliations`: exact paper, author position, institution,
  source string, matching method, and confidence;
- `affiliation_attempts`: resumable source-level audit records.

The DBLP four-digit author disambiguation suffix remains unchanged. The
frontend shows paper-specific affiliation references separately, for example
`Jiajun Wu 0001[1]`. It never assigns a paper-level institution list to an
author unless the source provides a reliable authorship mapping.

## Enrich abstracts

Create a local `.env` from `.env.example` and fill in the API keys. The real
`.env` file is ignored by Git.

Run a small DOI-matched sample first:

```powershell
python -m openpaper fetch-abstracts `
  --year 2024 `
  --limit 100
```

Then run all unresolved DOI records for the year:

```powershell
python -m openpaper fetch-abstracts --year 2024
```

The source priority defaults to Semantic Scholar followed by OpenAlex.
Semantic Scholar is queried in batches of up to 500 DOI identifiers; OpenAlex
is queried in batches of up to 100 DOI identifiers. Responses are only accepted
when the DOI lookup also has a compatible title and publication year.

Results are stored in SQLite with provenance and confidence fields. Every
source attempt is recorded in the `abstract_attempts` table. The command also
writes:

- `data/papers/abstracts_<year>.summary.json`: coverage and attempt report
- `data/papers/enriched/<year>.jsonl`: enriched yearly dataset export

Provider-specific HTML, JATS, MathML wrappers, HTML entities, Markdown
emphasis/links, and invalid extraction control characters are normalized
before storage. Literal paths such as `/r/Scams` and LaTeX commands such as
`\nabla` are preserved. Inline LaTeX is retained in `$...$` form so the web
frontend can render it with KaTeX and accessible MathML. To audit and migrate
an older database:

```powershell
python -m openpaper clean-abstracts `
  --database data/papers/openpaper.sqlite3 `
  --dry-run
python -m openpaper clean-abstracts `
  --database data/papers/openpaper.sqlite3
```

Papers without a DOI remain pending for venue-specific or reviewed title
matching.

Official proceedings providers handle the major no-DOI collections:

```powershell
python -m openpaper fetch-official-abstracts `
  --venue NeurIPS `
  --from-year 2020 `
  --to-year 2025 `
  --workers 16
```

The current adapters support AAAI OJS, ICML through PMLR, NeurIPS official
proceedings, ICLR 2020-2023 through OpenReview search, ICLR 2024-2025
official proceedings, USENIX Security, and NDSS. A Semantic Scholar bulk
venue/year fallback is available for still-unresolved unique title matches:

```powershell
python -m openpaper fetch-title-abstracts `
  --venue ICLR `
  --from-year 2020 `
  --to-year 2025
```

Official records use exact official-URL, unique normalized-title, or a
high-confidence unique fuzzy-title match. The title normalizer reconciles
common LaTeX and Unicode math notation. In addition to the abstract, the
collector stores the source URL, source paper identifier, match method and
confidence, fetch time, official DOI, PDF URL, and conference track when
available. Collection is committed in batches and can be safely resumed.

Candidates rejected by automatic validation remain in `review` state. A
manually approved candidate is stored with `match_method=manual_doi_review`
and an explicit source such as `openalex_manual_review`. Its DOI, title, year,
content checks, reviewer, notes, and verification URL are retained in the
`manual_abstract_reviews` table.

## Retry missing abstracts

Previously unavailable abstracts can appear later as publisher metadata and
preprint indexes are updated. Retry only papers whose most recent source
attempt is at least seven days old:

```powershell
python -m openpaper retry-missing-abstracts `
  --from-year 2020 `
  --to-year 2026 `
  --min-retry-days 7
```

The recovery order is:

1. DOI lookups through Semantic Scholar and OpenAlex;
2. configured official proceedings adapters;
3. per-paper Semantic Scholar closest-title matching;
4. ACM Digital Library pages for `10.1145/*` DOIs;
5. exact-title arXiv matching.

The title fallbacks accept a publication year difference of at most one year,
which covers a preprint followed by the conference version. They still require
a unique high-confidence title match. A preprint DOI never replaces an
existing publisher DOI.

Every run is stored in `abstract_recovery_runs`; every accepted or rejected
paper match is stored in `abstract_attempts`. The latest machine-readable
summary is written atomically to
`data/papers/missing_abstract_retry.summary.json`. Existing abstracts are
never overwritten.

Useful controls:

- `--min-retry-days 0`: force an immediate retry;
- `--venue ASPLOS --from-year 2026 --to-year 2026`: narrow the scope;
- `--limit 20`: run a small batch;
- `--skip-doi`, `--skip-official`, `--skip-title-match`, `--skip-acm`, or
  `--skip-arxiv`: disable individual stages.

The persistent worker replaces a platform-specific scheduled task:

```powershell
python -m openpaper worker
```

It stores schedules, queued work, run summaries, failures, and a single-worker
lock in SQLite. Metadata refresh checks the current and previous years on every
scheduled run and backfills any enabled source/year pair not yet present.
Only new papers need an author fetch. New papers automatically queue abstract
recovery; old missing abstracts remain eligible after the configured retry
age. A temporary provider failure is recorded but does not terminate the
worker. Every metadata refresh creates a verified online SQLite backup under
`data/backups` and retains the newest seven.

Run one job synchronously for diagnostics:

```powershell
python -m openpaper run-job metadata_sync
python -m openpaper run-job abstract_retry
python -m openpaper run-job affiliation_sync
```

## Publish and restore through GitHub

The Git repository contains application code and configuration, but it does
not contain runtime data or API keys. In particular, `.gitignore` excludes:

- `.env`;
- `secrets/*.txt`;
- the complete `data/` directory, including
  `data/papers/openpaper.sqlite3`.

Never remove the secret exclusions or commit a real API key. Before the first
push, verify the exclusions:

```powershell
git check-ignore -v .env
git check-ignore -v secrets/s2_api_key.txt
git check-ignore -v data/papers/openpaper.sqlite3
git status
```

Push the code to a preferably private GitHub repository:

```powershell
git add .
git commit -m "Initialize OpenPaper"
git branch -M main
git remote add origin git@github.com:YOUR_ACCOUNT/OpenPaper.git
git push -u origin main
```

### Publish the seed database separately

The SQLite database is currently several hundred MiB and cannot be stored as
a normal Git object. GitHub blocks regular repository files larger than
100 MiB. Keep the database out of Git history and publish a snapshot as a
GitHub Release asset instead. GitHub currently permits an individual Release
asset smaller than 2 GiB:

- <https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github>
- <https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases>

After installing and authenticating the GitHub CLI, create a versioned dataset
release:

```powershell
gh auth login
gh release create dataset-YYYY-MM-DD `
  "data/papers/openpaper.sqlite3#openpaper.sqlite3" `
  --repo YOUR_ACCOUNT/OpenPaper `
  --title "OpenPaper dataset YYYY-MM-DD" `
  --notes "OpenPaper SQLite seed database."
```

Use a new tag such as `dataset-2026-08-01` for a later snapshot. Do not replace
the database silently: versioned releases make deployments reproducible and
allow rollback.

### Restore a fresh clone in WSL

Clone into the WSL Linux filesystem rather than `/mnt/c` or `/mnt/d`:

```bash
cd /home/ucas
git clone git@github.com:YOUR_ACCOUNT/OpenPaper.git
cd OpenPaper
```

Download the database Release asset into the exact path expected by Compose:

```bash
mkdir -p data/papers
gh auth login
gh release download dataset-YYYY-MM-DD \
  --repo YOUR_ACCOUNT/OpenPaper \
  --pattern openpaper.sqlite3 \
  --dir data/papers
test -s data/papers/openpaper.sqlite3
ls -lh data/papers/openpaper.sqlite3
```

For a public repository, the Release asset can alternatively be downloaded
without the GitHub CLI:

```bash
curl -fL \
  "https://github.com/YOUR_ACCOUNT/OpenPaper/releases/download/dataset-YYYY-MM-DD/openpaper.sqlite3" \
  -o data/papers/openpaper.sqlite3
```

Create the two ignored Docker secret files. Reading the values interactively
keeps the keys out of shell history. The OpenAlex key may be empty, but its
file must still exist:

```bash
umask 077
mkdir -p secrets

read -rsp "Semantic Scholar API key: " openpaper_s2_key
printf '%s' "$openpaper_s2_key" > secrets/s2_api_key.txt
unset openpaper_s2_key
echo

read -rsp "OpenAlex API key (Enter for none): " openpaper_openalex_key
printf '%s' "$openpaper_openalex_key" > secrets/openalex_api_key.txt
unset openpaper_openalex_key
echo

chmod 600 secrets/*.txt
```

The Compose stack reads these secret files directly; copying `.env.example`
is not required for Docker deployment.

Verify Docker and start every service:

```bash
docker version
docker compose version
docker compose config
docker compose up -d --build
docker compose ps -a
curl http://127.0.0.1:8000/api/health
```

The first build can take several minutes. A healthy deployment has the
following lifecycle:

- `init`: `Exited (0)` after seeding, normalizing abstracts, and checking FTS;
- `secret-init`: `Exited (0)` after installing the API keys;
- `web`: `Up (healthy)`;
- `worker`: `Up`.

The two exited one-shot services are expected and do not indicate a failure.
Open <http://127.0.0.1:8000> from Windows after the health endpoint returns
`{"status":"ok"}`.

If initialization reports `OpenPaper seed database is missing`, verify
`data/papers/openpaper.sqlite3`. If Compose reports a missing secret, verify
both files under `secrets/`. Diagnose other startup failures with:

```bash
docker compose logs --tail=200 init secret-init web worker
```

For later code-only upgrades, keep the live database volume and rebuild:

```bash
git pull
docker compose up -d --build
```

Use `docker compose down` to stop the stack without deleting data. Do not use
`docker compose down -v` unless the live database, its backups, and installed
secret volume should all be deleted and the next start should reseed from the
downloaded Release snapshot.

## WSL and Docker deployment

Keep the deployed copy in the Linux filesystem, for example
`/home/ucas/OpenPaper`, instead of running it from `/mnt/d`. This gives SQLite,
Docker build contexts, and frontend assets native Linux filesystem behavior.
The Compose stack contains:

- a one-shot initializer that seeds the persistent database and verifies FTS;
- a web service exposed only on Windows/WSL loopback port 8000;
- a persistent worker for automatic metadata, abstract, and affiliation jobs;
- a named volume for the live database and its backups.

Prepare ignored Docker secret files once:

```bash
cd /home/ucas/OpenPaper
mkdir -p secrets
printf '%s' 'YOUR_SEMANTIC_SCHOLAR_KEY' > secrets/s2_api_key.txt
printf '%s' 'YOUR_OPENALEX_KEY' > secrets/openalex_api_key.txt
chmod 600 secrets/*.txt
```

OpenAlex can be queried without a key, but a key is recommended for more
predictable limits. An empty `openalex_api_key.txt` is accepted.

Build and start:

```bash
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8000/api/health
```

Then open <http://127.0.0.1:8000> from Windows. Override the host port with
`OPENPAPER_PORT=8080 docker compose up -d`. The binding intentionally remains
on `127.0.0.1`; change it only if access from other machines is desired.

If Docker Hub is unreachable on the current network, the base image registry
is configurable without editing the Dockerfile:

```bash
docker compose build --pull \
  --build-arg NODE_IMAGE=docker.m.daocloud.io/library/node:22-alpine \
  --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
docker compose up -d --no-build
```

The seed database is copied into the named volume only when the volume has no
database. On every initialization, abstract normalization is applied
idempotently before the FTS index is checked. Normal upgrades preserve the
live volume:

```bash
docker compose up -d --build
```

Stop without deleting data using `docker compose down`. Do not add `-v` unless
you explicitly want to delete the live database and reseed it on the next
start.

## Build one venue/year dataset

The unified pipeline accepts a configured venue acronym (or DBLP slug) and one
conference year:

```powershell
python -m openpaper build-dataset `
  --venue ASPLOS `
  --year 2024
```

It performs five ordered stages:

1. refresh that venue/year from the DBLP stream;
2. fetch and store ordered DBLP author signatures;
3. run DOI-based abstract providers in priority order;
4. run the configured official proceedings provider;
5. export the scoped dataset, missing-abstract queue, and completeness report.

Outputs use a stable scope directory:

- `data/datasets/<dblp_slug>/<year>/papers.jsonl`
- `data/datasets/<dblp_slug>/<year>/missing_abstracts.jsonl`
- `data/datasets/<dblp_slug>/<year>/summary.json`

Use already stored DBLP records without making a metadata request:

```powershell
python -m openpaper build-dataset `
  --venue ICLR `
  --year 2024 `
  --use-local-metadata
```

Useful workflow controls:

- `--metadata-only`: export titles and metadata without calling abstract APIs
- `--sources semantic_scholar,openalex`: set provider priority
- `--require-complete`: return exit code 2 if any abstract is still missing
- `--output-dir <path>`: choose another dataset root

The pipeline reports `complete: true` only when the main-proceedings scope is
non-empty and every paper has a non-empty title, ordered authors, and abstract.

## Export the canonical dataset

After enrichment, generate frontend-ready JSONL plus explicit audit queues:

```powershell
python -m openpaper export-dataset `
  --from-year 2020 `
  --to-year 2026 `
  --output-dir data/dataset
```

The export writes:

- `data/dataset/papers.jsonl`: canonical main-proceedings papers;
- `data/dataset/missing_abstracts.jsonl`: unresolved canonical papers;
- `data/dataset/associated_proceedings.jsonl`: preserved excluded records
  (associated proceedings and front matter, distinguished by `scope_reason`);
- `data/dataset/summary.json`: field coverage by venue/year and source.

`data/papers/openpaper.sqlite3` remains the primary queryable database and
contains the full provenance and normalized author tables.

Run the tests:

```powershell
python -m pytest -q
```
