from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from openpaper.abstracts import apply_official_records, ensure_abstract_schema
from openpaper.dblp import upsert_sqlite
from openpaper.official import parse_proceedings_page
from openpaper.recovery import (
    fetch_semantic_scholar_title_match,
    parse_arxiv_feed,
    recover_missing_abstracts,
    select_due_missing_abstracts,
)


DBLP_KEY = "conf/asplos/YuJ0CS26"
TITLE = (
    "Anvil: A General-Purpose Timing-Safe Hardware Description Language."
)


def _paper_record() -> dict[str, object]:
    return {
        "dblp_key": DBLP_KEY,
        "title": TITLE,
        "venue": "ASPLOS",
        "venue_name": (
            "International Conference on Architectural Support for "
            "Programming Languages and Operating Systems"
        ),
        "area": "architecture",
        "tier": "core",
        "year": 2026,
        "publication_year": 2026,
        "event_year": 2026,
        "doi": "10.1145/3779212.3790125",
        "dblp_url": f"https://dblp.org/rec/{DBLP_KEY}",
        "toc_url": "https://dblp.org/db/conf/asplos/asplos2026-2",
        "document_url": "https://doi.org/10.1145/3779212.3790125",
        "abstract": None,
        "abstract_source": None,
        "metadata_source": "dblp",
    }


ARXIV_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2503.19447v2</id>
    <published>2025-03-25T08:37:45Z</published>
    <title>
      Anvil: A General-Purpose Timing-Safe Hardware Description Language
    </title>
    <summary>A verified preprint abstract.</summary>
    <arxiv:doi>10.1145/3779212.3790125</arxiv:doi>
    <link title="pdf"
          href="http://arxiv.org/pdf/2503.19447v2"
          type="application/pdf" />
  </entry>
</feed>
"""


def test_parse_arxiv_feed_extracts_provenance() -> None:
    records = parse_arxiv_feed(ARXIV_FEED)

    assert len(records) == 1
    assert records[0]["source_id"] == "2503.19447v2"
    assert records[0]["year"] == 2025
    assert records[0]["abstract"] == "A verified preprint abstract."
    assert records[0]["url"].startswith("https://arxiv.org/abs/")
    assert records[0]["pdf_url"].startswith("https://arxiv.org/pdf/")


def test_acm_abstract_in_full_markup_is_parsed() -> None:
    parsed = parse_proceedings_page(
        """
        <html>
          <head>
            <meta name="citation_title" content="An ACM Paper">
            <meta name="citation_doi" content="10.1145/example">
          </head>
          <body>
            <div class="abstractSection abstractInFull">
              An <em>official</em> ACM abstract.
            </div>
          </body>
        </html>
        """
    )

    assert parsed["title"] == "An ACM Paper"
    assert parsed["abstract"] == "An official ACM abstract."


def test_recovery_prefers_official_page_before_api_provider(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    paper = _paper_record()
    paper.update(
        {
            "venue": "ICML",
            "venue_name": "International Conference on Machine Learning",
            "document_url": "https://icml.cc/virtual/2026/poster/64468",
        }
    )
    upsert_sqlite(database, [paper])
    order: list[str] = []

    def official_side_effect(
        database_path: Path,
        *,
        venue: str,
        year: int,
        candidate_keys: list[str],
        **_kwargs: object,
    ) -> list[dict[str, object]]:
        order.append("official")
        assert candidate_keys == [DBLP_KEY]
        apply_official_records(
            database_path,
            venue=venue,
            year=year,
            source="icml",
            records=[
                {
                    "source_id": "64468",
                    "title": TITLE.removesuffix("."),
                    "abstract": "An official ICML abstract.",
                    "year": year,
                    "url": "https://icml.cc/virtual/2026/poster/64468",
                }
            ],
            candidate_keys=candidate_keys,
        )
        return [{"source": "icml", "found": 1}]

    with (
        patch(
            "openpaper.recovery.enrich_official_scope",
            side_effect=official_side_effect,
        ),
        patch(
            "openpaper.recovery.enrich_abstracts",
            side_effect=lambda *args, **kwargs: order.append("api"),
        ) as api_mock,
    ):
        summary = recover_missing_abstracts(
            database,
            from_year=2026,
            to_year=2026,
            min_retry_days=0,
            sources=("openalex",),
            include_s2_title_match=False,
            include_acm=False,
            include_arxiv=False,
        )

    connection = sqlite3.connect(database)
    paper_row = connection.execute(
        "SELECT abstract, abstract_source, abstract_source_url FROM papers"
    ).fetchone()
    connection.close()

    assert order == ["official"]
    api_mock.assert_not_called()
    assert summary["recovered"] == 1
    assert paper_row == (
        "An official ICML abstract.",
        "icml",
        "https://icml.cc/virtual/2026/poster/64468",
    )


@patch("openpaper.recovery._request_json")
def test_semantic_scholar_title_match_normalizes_query(
    request_json,
) -> None:
    request_json.return_value = {
        "data": [
            {
                "paperId": "s2-anvil",
                "title": TITLE.removesuffix("."),
                "year": 2025,
                "abstract": "A Semantic Scholar abstract.",
                "externalIds": {"DOI": "10.48550/arXiv.2503.19447"},
                "url": "https://www.semanticscholar.org/paper/s2-anvil",
                "openAccessPdf": {
                    "url": "https://arxiv.org/pdf/2503.19447"
                },
            }
        ]
    }

    records = fetch_semantic_scholar_title_match(
        TITLE,
        api_key="test-key",
    )

    assert records[0]["source_id"] == "s2-anvil"
    assert records[0]["abstract"] == "A Semantic Scholar abstract."
    requested_url = request_json.call_args.args[0]
    assert "General-Purpose" not in requested_url
    assert "Timing-Safe" not in requested_url
    assert request_json.call_args.kwargs["headers"] == {
        "x-api-key": "test-key"
    }


def test_due_selection_respects_retry_age(tmp_path: Path) -> None:
    database = tmp_path / "papers.sqlite3"
    upsert_sqlite(database, [_paper_record()])
    now = datetime(2026, 7, 26, tzinfo=timezone.utc)
    connection = sqlite3.connect(database)
    with connection:
        ensure_abstract_schema(connection)
        connection.execute(
            """
            INSERT INTO abstract_attempts (
                dblp_key, source, lookup_id, status, attempted_at
            ) VALUES (?, 'openalex', ?, 'no_abstract', ?)
            """,
            (
                DBLP_KEY,
                "10.1145/3779212.3790125",
                now.isoformat(),
            ),
        )
    connection.close()

    waiting = select_due_missing_abstracts(
        database,
        from_year=2026,
        to_year=2026,
        min_retry_days=7,
        now=now,
    )
    immediate = select_due_missing_abstracts(
        database,
        from_year=2026,
        to_year=2026,
        min_retry_days=0,
        now=now,
    )

    assert waiting == []
    assert [paper["dblp_key"] for paper in immediate] == [DBLP_KEY]


@patch("openpaper.recovery.fetch_arxiv_title_records")
def test_recovery_run_fills_and_audits_arxiv_abstract(
    fetch_arxiv_title_records,
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    summary_path = tmp_path / "retry.summary.json"
    upsert_sqlite(database, [_paper_record()])
    fetch_arxiv_title_records.return_value = parse_arxiv_feed(
        ARXIV_FEED
    )

    summary = recover_missing_abstracts(
        database,
        from_year=2026,
        to_year=2026,
        min_retry_days=0,
        sources=(),
        include_official=False,
        include_s2_title_match=False,
        include_acm=False,
        include_arxiv=True,
        arxiv_delay_seconds=0,
        report_path=summary_path,
    )
    connection = sqlite3.connect(database)
    paper = connection.execute(
        """
        SELECT abstract, abstract_source, abstract_source_url,
               source_paper_id, match_method
        FROM papers
        WHERE dblp_key = ?
        """,
        (DBLP_KEY,),
    ).fetchone()
    run = connection.execute(
        """
        SELECT status, selected, recovered, remaining_scope
        FROM abstract_recovery_runs
        WHERE run_id = ?
        """,
        (summary["run_id"],),
    ).fetchone()
    connection.close()

    assert summary["recovered"] == 1
    assert summary["missing_after"] == 0
    assert summary_path.exists()
    assert paper == (
        "A verified preprint abstract.",
        "arxiv",
        "https://arxiv.org/abs/2503.19447v2",
        "2503.19447v2",
        "title_venue_year",
    )
    assert run == ("completed", 1, 1, 0)


@patch("openpaper.recovery.fetch_semantic_scholar_title_match")
def test_title_match_accepts_preprint_doi_without_replacing_publisher_doi(
    fetch_title_match,
    tmp_path: Path,
) -> None:
    database = tmp_path / "papers.sqlite3"
    upsert_sqlite(database, [_paper_record()])
    fetch_title_match.return_value = [
        {
            "source_id": "s2-anvil",
            "title": TITLE.removesuffix("."),
            "abstract": "Recovered from the matching preprint.",
            "year": 2025,
            "url": "https://www.semanticscholar.org/paper/s2-anvil",
            "pdf_url": "https://arxiv.org/pdf/2503.19447",
            "doi": "10.48550/arXiv.2503.19447",
        }
    ]

    with patch.dict("os.environ", {"S2_API_KEY": "test-key"}):
        summary = recover_missing_abstracts(
            database,
            from_year=2026,
            to_year=2026,
            min_retry_days=0,
            sources=(),
            include_official=False,
            include_s2_title_match=True,
            include_acm=False,
            include_arxiv=False,
            s2_title_delay_seconds=0,
        )

    connection = sqlite3.connect(database)
    paper = connection.execute(
        """
        SELECT abstract, abstract_source, doi, pdf_url
        FROM papers
        WHERE dblp_key = ?
        """,
        (DBLP_KEY,),
    ).fetchone()
    attempt = connection.execute(
        """
        SELECT source, status, source_paper_id
        FROM abstract_attempts
        WHERE dblp_key = ?
        ORDER BY attempted_at DESC
        LIMIT 1
        """,
        (DBLP_KEY,),
    ).fetchone()
    connection.close()

    assert summary["recovered_keys"] == [DBLP_KEY]
    assert paper == (
        "Recovered from the matching preprint.",
        "semantic_scholar_title_match",
        "10.1145/3779212.3790125",
        "https://arxiv.org/pdf/2503.19447",
    )
    assert attempt == (
        "semantic_scholar_title_match",
        "found",
        "s2-anvil",
    )
