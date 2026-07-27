from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from openpaper.affiliations import (
    AffiliationError,
    enrich_affiliations,
    ensure_affiliation_schema,
)
from openpaper.abstracts import (
    AbstractError,
    enrich_abstracts,
    enrich_title_matched_abstracts,
)
from openpaper.dblp import (
    DblpError,
    classify_paper_scope,
    collect_dblp_authors,
    collect_dblp_papers,
)
from openpaper.export import ExportError, export_dataset
from openpaper.pipeline import PipelineError, run_dataset_pipeline
from openpaper.publications import (
    PublicationSourceError,
    sync_prepublication_sources,
)
from openpaper.recovery import RecoveryError, recover_missing_abstracts
from openpaper.official import (
    OfficialSourceError,
    collect_official_abstracts,
)
from openpaper.search import SearchError, ensure_search_schema
from openpaper.scheduler import SchedulerError, run_job_once, run_worker
from openpaper.settings import SettingsError
from openpaper.text import (
    TextNormalizationError,
    clean_database_abstracts,
)
from openpaper.venues import (
    ConfigError,
    canonicalize_venue_acronym,
    generate_dblp_venue_links,
    load_venue_config,
)


DEFAULT_CONFIG_PATH = Path("config/venues.json")
DEFAULT_OUTPUT_PATH = Path("data/dblp_venues.json")
DEFAULT_PAPERS_DIR = Path("data/papers")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openpaper",
        description="OpenPaper data collection commands.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    generate = subparsers.add_parser(
        "generate-dblp-links",
        help="Generate canonical DBLP links from the venue configuration.",
    )
    generate.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Venue config path (default: {DEFAULT_CONFIG_PATH.as_posix()}).",
    )
    generate.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Output JSON path (default: {DEFAULT_OUTPUT_PATH.as_posix()}).",
    )

    fetch = subparsers.add_parser(
        "fetch-dblp-papers",
        help="Fetch DBLP paper metadata and build JSONL/SQLite datasets.",
    )
    fetch.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Venue config path (default: {DEFAULT_CONFIG_PATH.as_posix()}).",
    )
    fetch.add_argument("--from-year", type=int, default=2020)
    fetch.add_argument("--to-year", type=int, default=datetime.now().year)
    fetch.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_PAPERS_DIR,
        help=f"Dataset directory (default: {DEFAULT_PAPERS_DIR.as_posix()}).",
    )

    authors = subparsers.add_parser(
        "fetch-dblp-authors",
        help="Fetch ordered DBLP author signatures into SQLite.",
    )
    authors.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
    )
    authors.add_argument("--from-year", type=int, default=2020)
    authors.add_argument("--to-year", type=int, default=datetime.now().year)
    authors.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    authors.add_argument(
        "--summary",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "dblp_authors.summary.json",
    )

    classify = subparsers.add_parser(
        "classify-scope",
        help="Classify main and associated proceedings records.",
    )
    classify.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
    )
    classify.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    classify.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview classifications without updating the database.",
    )
    classify.add_argument(
        "--summary",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "scope_classification.summary.json",
        help="Write the aggregate and per-source classification audit.",
    )

    official = subparsers.add_parser(
        "fetch-official-abstracts",
        help="Fetch abstracts from a venue's official proceedings source.",
    )
    official.add_argument("--venue", required=True)
    official.add_argument("--from-year", type=int, required=True)
    official.add_argument("--to-year", type=int, required=True)
    official.add_argument(
        "--workers",
        type=int,
        default=16,
        help="Concurrent workers for official proceedings pages.",
    )
    official.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    official.add_argument(
        "--summary",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "official_abstracts.summary.json",
    )

    prepublications = subparsers.add_parser(
        "sync-prepublications",
        help=(
            "Create or refresh provisional papers from configured "
            "official sources."
        ),
    )
    prepublications.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
    )
    prepublications.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    prepublications.add_argument(
        "--year",
        type=int,
        default=datetime.now().year,
    )
    prepublications.add_argument(
        "--venue",
        help="Optional configured venue acronym.",
    )
    prepublications.add_argument(
        "--summary",
        type=Path,
        default=(
            DEFAULT_PAPERS_DIR
            / "prepublication_sync.summary.json"
        ),
    )

    enrich = subparsers.add_parser(
        "fetch-abstracts",
        help="Enrich papers with DOI-matched abstracts from external APIs.",
    )
    enrich.add_argument("--year", type=int, required=True)
    enrich.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    enrich.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
    )
    enrich.add_argument(
        "--sources",
        default="semantic_scholar,openalex",
        help="Comma-separated source priority order.",
    )
    enrich.add_argument(
        "--limit",
        type=int,
        help="Only process this many unresolved DOI papers.",
    )
    enrich.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_PAPERS_DIR,
    )

    title_enrich = subparsers.add_parser(
        "fetch-title-abstracts",
        help="Fill unresolved abstracts using venue/year/title matching.",
    )
    title_enrich.add_argument("--venue", required=True)
    title_enrich.add_argument("--from-year", type=int, required=True)
    title_enrich.add_argument("--to-year", type=int, required=True)
    title_enrich.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    title_enrich.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
    )
    title_enrich.add_argument(
        "--summary",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "title_abstracts.summary.json",
    )

    pipeline = subparsers.add_parser(
        "build-dataset",
        help="Build one venue/year title-and-abstract dataset.",
    )
    pipeline.add_argument("--venue", required=True)
    pipeline.add_argument("--year", type=int, required=True)
    pipeline.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
    )
    pipeline.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    pipeline.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
    )
    pipeline.add_argument(
        "--sources",
        default="semantic_scholar,openalex",
        help="Comma-separated source priority order.",
    )
    pipeline.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/datasets"),
    )
    pipeline.add_argument(
        "--use-local-metadata",
        action="store_true",
        help="Skip DBLP refresh and use records already in SQLite.",
    )
    pipeline.add_argument(
        "--metadata-only",
        action="store_true",
        help="Skip abstract providers and only export DBLP metadata.",
    )
    pipeline.add_argument(
        "--require-complete",
        action="store_true",
        help="Return exit code 2 unless every paper has an abstract.",
    )

    export = subparsers.add_parser(
        "export-dataset",
        help="Export the canonical searchable dataset and audit queues.",
    )
    export.add_argument("--from-year", type=int, default=2020)
    export.add_argument(
        "--to-year",
        type=int,
        default=datetime.now().year,
    )
    export.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    export.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/dataset"),
    )

    search_index = subparsers.add_parser(
        "build-search-index",
        help="Create or rebuild the local SQLite full-text search index.",
    )
    search_index.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    search_index.add_argument(
        "--rebuild",
        action="store_true",
        help="Rebuild all search terms from the current papers table.",
    )

    clean_abstracts = subparsers.add_parser(
        "clean-abstracts",
        help=(
            "Normalize stored provider markup and inline mathematical text."
        ),
    )
    clean_abstracts.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    clean_abstracts.add_argument(
        "--dry-run",
        action="store_true",
        help="Report changes without updating the database.",
    )

    serve = subparsers.add_parser(
        "serve",
        help="Serve the local search API and built frontend.",
    )
    serve.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    serve.add_argument(
        "--frontend",
        type=Path,
        default=Path("frontend/dist"),
    )
    serve.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    worker = subparsers.add_parser(
        "worker",
        help="Run the persistent automatic update worker.",
    )
    worker.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    worker.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
    )
    worker.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
    )
    worker.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
    )
    worker.add_argument("--poll-seconds", type=int, default=30)
    worker.add_argument("--once", action="store_true")

    run_job = subparsers.add_parser(
        "run-job",
        help="Run one automated data job immediately.",
    )
    run_job.add_argument(
        "job_type",
        choices=(
            "metadata_sync",
            "abstract_retry",
            "affiliation_sync",
        ),
    )
    run_job.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    run_job.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
    )
    run_job.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
    )
    run_job.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
    )

    affiliations = subparsers.add_parser(
        "fetch-affiliations",
        help="Fetch paper-level author affiliations from OpenAlex.",
    )
    affiliations.add_argument("--from-year", type=int, default=2020)
    affiliations.add_argument(
        "--to-year",
        type=int,
        default=datetime.now().year,
    )
    affiliations.add_argument(
        "--venue",
        help="Optional configured venue acronym.",
    )
    affiliations.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    affiliations.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
    )
    affiliations.add_argument(
        "--limit",
        type=int,
        help="Only process this many unresolved DOI papers.",
    )
    affiliations.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent OpenAlex batch requests (default: 4).",
    )
    affiliations.add_argument(
        "--refresh",
        action="store_true",
        help="Retry papers that already have an affiliation status.",
    )
    affiliations.add_argument(
        "--summary",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "affiliations.summary.json",
    )

    retry_abstracts = subparsers.add_parser(
        "retry-missing-abstracts",
        help=(
            "Retry unresolved abstracts using APIs, official pages, "
            "ACM Digital Library, and arXiv."
        ),
    )
    retry_abstracts.add_argument("--from-year", type=int, default=2020)
    retry_abstracts.add_argument(
        "--to-year",
        type=int,
        default=datetime.now().year,
    )
    retry_abstracts.add_argument(
        "--venue",
        help="Optional configured venue acronym.",
    )
    retry_abstracts.add_argument(
        "--min-retry-days",
        type=int,
        default=7,
        help=(
            "Only retry papers whose latest attempt is at least this "
            "many days old (default: 7)."
        ),
    )
    retry_abstracts.add_argument(
        "--limit",
        type=int,
        help="Only retry this many due papers.",
    )
    retry_abstracts.add_argument(
        "--sources",
        default="semantic_scholar,openalex",
        help="Comma-separated DOI source priority order.",
    )
    retry_abstracts.add_argument(
        "--skip-doi",
        action="store_true",
        help="Skip DOI-based Semantic Scholar and OpenAlex retries.",
    )
    retry_abstracts.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
    )
    retry_abstracts.add_argument(
        "--skip-official",
        action="store_true",
        help="Skip configured official proceedings adapters.",
    )
    retry_abstracts.add_argument(
        "--skip-title-match",
        action="store_true",
        help="Skip per-paper Semantic Scholar closest-title recovery.",
    )
    retry_abstracts.add_argument(
        "--skip-acm",
        action="store_true",
        help="Skip ACM Digital Library page recovery.",
    )
    retry_abstracts.add_argument(
        "--skip-arxiv",
        action="store_true",
        help="Skip exact-title arXiv recovery.",
    )
    retry_abstracts.add_argument(
        "--title-match-delay",
        type=float,
        default=1.05,
        help=(
            "Delay between Semantic Scholar title requests in seconds "
            "(default: 1.05)."
        ),
    )
    retry_abstracts.add_argument(
        "--acm-delay",
        type=float,
        default=1.0,
        help="Delay between ACM page requests in seconds.",
    )
    retry_abstracts.add_argument(
        "--arxiv-delay",
        type=float,
        default=3.1,
        help="Delay between arXiv API requests in seconds.",
    )
    retry_abstracts.add_argument(
        "--database",
        type=Path,
        default=DEFAULT_PAPERS_DIR / "openpaper.sqlite3",
    )
    retry_abstracts.add_argument(
        "--summary",
        type=Path,
        default=(
            DEFAULT_PAPERS_DIR
            / "missing_abstract_retry.summary.json"
        ),
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.command == "generate-dblp-links":
            result = generate_dblp_venue_links(args.config, args.output)
            print(
                f"Wrote {len(result['venues'])} DBLP venue links to "
                f"{args.output.as_posix()}"
            )
            return 0
        if args.command == "fetch-dblp-papers":
            stem = f"dblp_papers_{args.from_year}_{args.to_year}"
            output_path = args.output_dir / f"{stem}.jsonl"
            summary_path = args.output_dir / f"{stem}.summary.json"
            sqlite_path = args.output_dir / "openpaper.sqlite3"

            def report_progress(year: int, count: int) -> None:
                print(f"{year}: fetched {count} papers", flush=True)

            summary = collect_dblp_papers(
                args.config,
                from_year=args.from_year,
                to_year=args.to_year,
                output_path=output_path,
                sqlite_path=sqlite_path,
                summary_path=summary_path,
                partitions_dir=args.output_dir / "by_year",
                progress=report_progress,
            )
            print(
                f"Wrote {summary['total_records']} papers to "
                f"{output_path.as_posix()} and {sqlite_path.as_posix()}"
            )
            return 0
        if args.command == "fetch-dblp-authors":
            def report_author_progress(
                year: int,
                papers: int,
                signatures: int,
            ) -> None:
                print(
                    f"{year}: {papers} papers, "
                    f"{signatures} author signatures",
                    flush=True,
                )

            summary = collect_dblp_authors(
                args.config,
                args.database,
                from_year=args.from_year,
                to_year=args.to_year,
                progress=report_author_progress,
            )
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(
                f"Wrote {summary['author_signatures']} author signatures "
                f"to {args.database.as_posix()}"
            )
            return 0
        if args.command == "classify-scope":
            summary = classify_paper_scope(
                args.config,
                args.database,
                dry_run=args.dry_run,
            )
            counts = summary["scope_counts"]
            excluded = ", ".join(
                f"{reason}={count}"
                for reason, count in counts.items()
                if reason != "main_proceedings" and count
            )
            action = "Would classify" if args.dry_run else "Classified"
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(
                f"{action} {summary['total_records']} records: "
                f"{counts.get('main_proceedings', 0)} main, "
                f"{summary['excluded_records']} excluded "
                f"({excluded or 'none'}); "
                f"{summary['changed_records']} changes; "
                f"wrote {args.summary.as_posix()}"
            )
            return 0
        if args.command == "fetch-official-abstracts":
            def report_official_progress(
                processed: int,
                total: int,
                found: int,
            ) -> None:
                print(
                    f"official pages: {processed}/{total}, "
                    f"{found} abstracts stored",
                    flush=True,
                )

            summary = collect_official_abstracts(
                args.database,
                venue=args.venue,
                from_year=args.from_year,
                to_year=args.to_year,
                workers=args.workers,
                progress=report_official_progress,
            )
            if not summary["runs"]:
                raise OfficialSourceError(
                    "no official provider is configured for "
                    f"{args.venue} in the requested year range"
                )
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            for report in summary["runs"]:
                print(
                    f"{report['venue']} {report['year']} via "
                    f"{report['source']}: {report['found']} found, "
                    f"{report['remaining']} remaining",
                    flush=True,
                )
            return 0
        if args.command == "sync-prepublications":
            _, catalog = load_venue_config(args.config)
            selected = catalog
            if args.venue:
                canonical = canonicalize_venue_acronym(
                    args.venue,
                    (venue.acronym for venue in catalog),
                )
                if canonical is None:
                    raise PublicationSourceError(
                        f"unknown configured venue: {args.venue}"
                    )
                selected = [
                    venue
                    for venue in catalog
                    if venue.acronym == canonical
                ]
            summary = sync_prepublication_sources(
                args.database,
                args.config,
                year=args.year,
                venues=selected,
            )
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(
                f"{args.year}: fetched {summary['fetched']} official "
                f"records, inserted {summary['inserted']}, updated "
                f"{summary['updated']}, matched "
                f"{summary['matched_published']} published papers"
            )
            return 0
        if args.command == "fetch-abstracts":
            sources = tuple(
                source.strip()
                for source in args.sources.split(",")
                if source.strip()
            )

            def report_abstract_progress(
                source: str,
                batch_number: int,
                total_batches: int,
                found: int,
            ) -> None:
                print(
                    f"{source}: batch {batch_number}/{total_batches}, "
                    f"found {found} abstracts",
                    flush=True,
                )

            report = enrich_abstracts(
                args.database,
                year=args.year,
                sources=sources,
                env_path=args.env_file,
                limit=args.limit,
                report_path=(
                    args.output_dir
                    / f"abstracts_{args.year}.summary.json"
                ),
                export_path=(
                    args.output_dir
                    / "enriched"
                    / f"{args.year}.jsonl"
                ),
                progress=report_abstract_progress,
            )
            print(
                f"{args.year}: {report['abstracts']['after']}/"
                f"{report['scope']['total_papers']} papers now have abstracts"
            )
            return 0
        if args.command == "fetch-title-abstracts":
            reports = []
            for year in range(args.from_year, args.to_year + 1):
                def report_title_progress(
                    page: int,
                    records: int,
                    *,
                    current_year: int = year,
                ) -> None:
                    print(
                        f"{args.venue} {current_year}: "
                        f"Semantic Scholar page {page}, "
                        f"{records} candidates",
                        flush=True,
                    )

                report = enrich_title_matched_abstracts(
                    args.database,
                    venue=args.venue,
                    year=year,
                    env_path=args.env_file,
                    progress=report_title_progress,
                )
                reports.append(report)
                print(
                    f"{args.venue} {year}: {report['found']} found, "
                    f"{report['remaining']} remaining",
                    flush=True,
                )
            summary = {
                "venue": args.venue,
                "from_year": args.from_year,
                "to_year": args.to_year,
                "runs": reports,
                "found": sum(report["found"] for report in reports),
            }
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return 0
        if args.command == "build-dataset":
            sources = tuple(
                source.strip()
                for source in args.sources.split(",")
                if source.strip()
            )

            def report_pipeline_progress(stage: str, message: str) -> None:
                print(f"[{stage}] {message}", flush=True)

            summary = run_dataset_pipeline(
                config_path=args.config,
                database_path=args.database,
                env_path=args.env_file,
                output_root=args.output_dir,
                venue_selector=args.venue,
                year=args.year,
                sources=sources,
                refresh_metadata=not args.use_local_metadata,
                metadata_only=args.metadata_only,
                progress=report_pipeline_progress,
            )
            records = summary["records"]
            print(
                f"{summary['request']['venue']} {args.year}: "
                f"{records['with_abstract']}/{records['total']} "
                "papers have abstracts"
            )
            if args.require_complete and not summary["complete"]:
                return 2
            return 0
        if args.command == "export-dataset":
            summary = export_dataset(
                args.database,
                from_year=args.from_year,
                to_year=args.to_year,
                output_directory=args.output_dir,
            )
            records = summary["records"]
            print(
                f"Exported {records['total']} main-proceedings papers: "
                f"{records['with_abstract']} abstracts, "
                f"{records['missing_abstract']} missing"
            )
            return 0
        if args.command == "build-search-index":
            summary = ensure_search_schema(
                args.database,
                rebuild=args.rebuild,
            )
            action = "Rebuilt" if summary["rebuilt"] else "Checked"
            print(
                f"{action} search index for "
                f"{summary['indexed_papers']} papers"
            )
            return 0
        if args.command == "clean-abstracts":
            summary = clean_database_abstracts(
                args.database,
                dry_run=args.dry_run,
            )
            action = "Would normalize" if args.dry_run else "Normalized"
            print(
                f"{action} {summary['updated']} of "
                f"{summary['scanned']} abstracts; "
                f"source markup {summary['source_markup_before']} -> "
                f"{summary['source_markup_after']}"
            )
            return 0
        if args.command == "serve":
            ensure_search_schema(args.database)
            connection = sqlite3.connect(args.database)
            try:
                with connection:
                    ensure_affiliation_schema(connection)
            finally:
                connection.close()
            try:
                import uvicorn
            except ImportError as exc:
                raise RuntimeError(
                    "Uvicorn is not installed; run "
                    "`python -m pip install -r requirements.txt`"
                ) from exc
            from openpaper.web import create_app

            uvicorn.run(
                create_app(
                    database_path=args.database,
                    frontend_path=args.frontend,
                    config_path=args.config,
                ),
                host=args.host,
                port=args.port,
            )
            return 0
        if args.command == "worker":
            run_worker(
                args.database,
                args.config,
                env_path=args.env_file,
                data_directory=args.data_dir,
                poll_seconds=args.poll_seconds,
                once=args.once,
            )
            return 0
        if args.command == "run-job":
            result = run_job_once(
                args.database,
                args.config,
                job_type=args.job_type,
                env_path=args.env_file,
                data_directory=args.data_dir,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "fetch-affiliations":
            def report_affiliation_progress(
                completed: int,
                total: int,
                stored: int,
            ) -> None:
                if completed != total and completed % 10 != 0:
                    return
                print(
                    f"OpenAlex affiliations: {completed}/{total} batches, "
                    f"{stored} author-institution links stored",
                    flush=True,
                )

            summary = enrich_affiliations(
                args.database,
                from_year=args.from_year,
                to_year=args.to_year,
                venue=args.venue,
                env_path=args.env_file,
                limit=args.limit,
                workers=args.workers,
                refresh=args.refresh,
                report_path=args.summary,
                progress=report_affiliation_progress,
            )
            results = summary["results"]
            print(
                f"Affiliations: {results['found']} complete, "
                f"{results['partial']} partial, "
                f"{results['affiliations_stored']} links stored"
            )
            return 0
        if args.command == "retry-missing-abstracts":
            sources = (
                ()
                if args.skip_doi
                else tuple(
                    source.strip()
                    for source in args.sources.split(",")
                    if source.strip()
                )
            )

            def report_recovery_progress(
                stage: str,
                message: str,
            ) -> None:
                print(f"[{stage}] {message}", flush=True)

            summary = recover_missing_abstracts(
                args.database,
                from_year=args.from_year,
                to_year=args.to_year,
                venue=args.venue,
                min_retry_days=args.min_retry_days,
                limit=args.limit,
                sources=sources,
                env_path=args.env_file,
                include_official=not args.skip_official,
                include_s2_title_match=not args.skip_title_match,
                include_acm=not args.skip_acm,
                include_arxiv=not args.skip_arxiv,
                s2_title_delay_seconds=args.title_match_delay,
                acm_delay_seconds=args.acm_delay,
                arxiv_delay_seconds=args.arxiv_delay,
                report_path=args.summary,
                progress=report_recovery_progress,
            )
            print(
                f"Missing abstracts: selected {summary['selected']}, "
                f"recovered {summary['recovered']}, "
                f"scope remaining {summary['missing_after']}"
            )
            return 2 if summary["errors"] else 0
    except (
        AffiliationError,
        AbstractError,
        ConfigError,
        DblpError,
        ExportError,
        OSError,
        OfficialSourceError,
        PipelineError,
        PublicationSourceError,
        RecoveryError,
        RuntimeError,
        SchedulerError,
        SearchError,
        SettingsError,
        TextNormalizationError,
        sqlite3.Error,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 1
