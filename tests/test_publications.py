from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

from openpaper.dblp import upsert_authors, upsert_sqlite
from openpaper.publications import (
    PublicationSourceBlockedError,
    PublicationSourceTransportError,
    fetch_neurips_schedule_records,
    fetch_simple_page_records,
    ingest_prepublication_records,
    parse_aaai_issue_links,
    parse_architecture_program,
    parse_ccs_accepted_papers,
    parse_ccs_accepted_papers_html,
    parse_icml_schedule,
    parse_ieee_sp_accepted_papers,
    parse_ndss_accepted_papers,
    parse_neurips_schedule,
    parse_ojs_issue,
    parse_proceedings_index,
    parse_researchr_main_track,
    parse_usenix_accepted_papers,
)
from openpaper.venues import PrepublicationSource, load_venue_config


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "venues.json"

USENIX_HTML = """
<article id="node-123" class="node node-paper view-mode-schedule">
  <h2>
    <a href="/conference/usenixsecurity26/presentation/example">
      A Provisional Security Paper
    </a>
  </h2>
  <div class="field-name-field-paper-people-text">
    <div><p>
      Alice Example and Bob Example,
      <em>Example University; Example Labs;</em>
      Carol Example, <em>Another University</em>
    </p></div>
  </div>
  <div class="field-name-field-paper-description-long">
    <p>An <strong>official</strong> abstract.</p>
  </div>
</article>
"""

CCS_HTML = """
<table class="accepted-papers-table">
  <tr><th>Title</th><th>Author</th></tr>
  <tr>
    <td>Secure Table Example</td>
    <td>Alice Example (Example University)<br />
        Bob Example (Example Labs)</td>
  </tr>
</table>
"""

ICML_SCHEDULE_HTML = """
<div class="showDetailBtn">
  <div class="maincard narrower poster" id="maincard_66575">
    <div class="maincardBody">A Vision Paper</div>
    <div class="maincardFooter">Alice Example ? Bob Example</div>
    <span class="nowrap">
      [<a href="https://openreview.net/forum?id=example" title="OpenReview">
        <i class="fas fa-link" aria-hidden="true"></i> OpenReview
      </a>]&nbsp;
    </span>
  </div>
</div>
"""

ICML_ABSTRACTS_JSON = '{"66575": "An ICML abstract."}'


def _usenix_venue():
    _, venues = load_venue_config(CONFIG_PATH)
    return next(
        venue
        for venue in venues
        if venue.acronym == "USENIX Security"
    )


def _neurips_source():
    _, venues = load_venue_config(CONFIG_PATH)
    venue = next(item for item in venues if item.acronym == "NeurIPS")
    return venue.prepublication_sources[0]


def _dblp_record() -> dict[str, object]:
    return {
        "dblp_key": "conf/uss/Example26",
        "title": "A Provisional Security Paper.",
        "venue": "USENIX Security",
        "venue_name": "USENIX Security Symposium",
        "area": "security",
        "tier": "core",
        "publication_type": "conference",
        "year": 2026,
        "publication_year": 2026,
        "event_year": 2026,
        "doi": "10.1234/example",
        "dblp_url": "https://dblp.org/rec/conf/uss/Example26",
        "toc_url": "https://dblp.org/db/conf/uss/uss2026",
        "document_url": (
            "https://www.usenix.org/conference/usenixsecurity26/"
            "presentation/example"
        ),
        "abstract": None,
        "abstract_source": None,
        "metadata_source": "dblp",
        "is_in_scope": 1,
        "scope_reason": "main_proceedings",
    }


def test_usenix_accepted_page_parser_maps_authors_and_affiliations() -> None:
    records = parse_usenix_accepted_papers(
        USENIX_HTML,
        base_url=(
            "https://www.usenix.org/conference/"
            "usenixsecurity26/cycle1-accepted-papers"
        ),
        year=2026,
    )

    assert len(records) == 1
    assert records[0]["title"] == "A Provisional Security Paper"
    assert records[0]["abstract"] == "An official abstract."
    assert records[0]["track"] == "Cycle 1"
    assert records[0]["authors"] == [
        {
            "name": "Alice Example",
            "affiliations": ["Example University", "Example Labs"],
        },
        {
            "name": "Bob Example",
            "affiliations": ["Example University", "Example Labs"],
        },
        {
            "name": "Carol Example",
            "affiliations": ["Another University"],
        },
    ]


def test_usenix_technical_sessions_parser_labels_canonical_track() -> None:
    records = parse_usenix_accepted_papers(
        USENIX_HTML,
        base_url=(
            "https://www.usenix.org/conference/"
            "usenixsecurity26/technical-sessions"
        ),
        year=2026,
    )

    assert records[0]["track"] == "Technical Sessions"


def test_ccs_html_parser_maps_title_authors_and_affiliations() -> None:
    records = parse_ccs_accepted_papers_html(
        CCS_HTML,
        base_url="https://www.sigsac.org/ccs/CCS2026/program/accepted-papers.html",
        year=2026,
    )

    assert records == [
        {
            "source_id": "secure-table-example",
            "title": "Secure Table Example",
            "authors": [
                {
                    "name": "Alice Example",
                    "affiliations": ["Example University"],
                },
                {
                    "name": "Bob Example",
                    "affiliations": ["Example Labs"],
                },
            ],
            "year": 2026,
            "url": "https://www.sigsac.org/ccs/CCS2026/program/accepted-papers.html#secure-table-example",
            "track": "First Cycle",
        }
    ]


@patch("openpaper.publications._request_text")
@patch("openpaper.publications._request_text_via_reader")
def test_blocked_prepublication_page_is_marked_as_blocked(
    reader,
    request_text,
) -> None:
    request_text.side_effect = PublicationSourceBlockedError(
        "source returned an anti-bot challenge"
    )
    reader.return_value = None
    source = PrepublicationSource(
        source_id="ccs_prepublication",
        adapter="ccs_accepted_papers_html",
        url_templates=("https://example.test/ccs/{year}",),
        start_year=2026,
    )

    records, errors = fetch_simple_page_records(
        source,
        year=2026,
        parser=parse_ccs_accepted_papers_html,
    )

    assert records == []
    assert errors == [
        {
            "url": "https://example.test/ccs/2026",
            "error": "source returned an anti-bot challenge",
            "kind": "blocked",
        }
    ]


@patch("openpaper.publications._request_text")
@patch("openpaper.publications._request_text_via_reader")
def test_blocked_page_uses_official_html_reader_fallback(
    reader,
    request_text,
) -> None:
    request_text.side_effect = PublicationSourceBlockedError(
        "source returned an anti-bot challenge"
    )
    reader.return_value = CCS_HTML
    source = PrepublicationSource(
        source_id="ccs_prepublication",
        adapter="ccs_accepted_papers_html",
        url_templates=("https://example.test/ccs/{year}",),
        start_year=2026,
    )

    records, errors = fetch_simple_page_records(
        source,
        year=2026,
        parser=parse_ccs_accepted_papers_html,
    )

    assert records[0]["title"] == "Secure Table Example"
    assert errors == []
    reader.assert_called_once_with("https://example.test/ccs/2026")


@patch("openpaper.publications._request_text")
@patch("openpaper.publications._request_text_via_reader")
def test_micro_page_from_previous_year_is_rejected(
    reader,
    request_text,
) -> None:
    request_text.return_value = """
    <html><head><title>MICRO 2025: Main Program</title></head>
    <body><div class="paper"><div class="paper-title">Old Paper</div>
    <div class="paper-authors">Alice (Example University)</div></div></body></html>
    """
    source = PrepublicationSource(
        source_id="micro_program",
        adapter="architecture_program",
        url_templates=("https://example.test/micro{micro_number}/program/",),
        start_year=2026,
    )

    records, errors = fetch_simple_page_records(
        source,
        year=2026,
        parser=parse_architecture_program,
    )

    assert records == []
    assert errors == [
        {
            "url": "https://example.test/micro59/program/",
            "error": "MICRO page declares year 2025, expected 2026",
            "kind": "not_available",
        }
    ]
    reader.assert_not_called()


@patch("openpaper.publications._request_text")
@patch("openpaper.publications._request_text_via_reader")
def test_transport_failure_uses_official_html_reader_fallback(
    reader,
    request_text,
) -> None:
    request_text.side_effect = PublicationSourceTransportError(
        "source connection closed"
    )
    reader.return_value = CCS_HTML
    source = PrepublicationSource(
        source_id="sp_prepublication",
        adapter="ieee_sp_accepted_papers",
        url_templates=("https://example.test/sp/{year}",),
        start_year=2026,
    )

    records, errors = fetch_simple_page_records(
        source,
        year=2026,
        parser=parse_ccs_accepted_papers_html,
    )

    assert records[0]["title"] == "Secure Table Example"
    assert errors == []


def test_icml_schedule_parser_merges_abstract_json() -> None:
    records = parse_icml_schedule(
        ICML_SCHEDULE_HTML,
        ICML_ABSTRACTS_JSON,
        base_url="https://icml.cc/Conferences/2026/Schedule?type=Poster",
        year=2026,
    )

    assert records == [
        {
            "source_id": "66575",
            "title": "A Vision Paper",
            "authors": [
                {"name": "Alice Example", "affiliations": []},
                {"name": "Bob Example", "affiliations": []},
            ],
            "abstract": "An ICML abstract.",
            "year": 2026,
            "url": "https://icml.cc/virtual/2026/poster/66575",
            "track": "Poster",
        }
    ]


def test_neurips_schedule_parses_current_cards() -> None:
    records = parse_neurips_schedule(
        """
        <div class="maincard poster" id="maincard_119235">
          <div class="maincardBody">A Current NeurIPS Paper</div>
          <div class="maincardFooter">Alice Example ⋅ Bob Example</div>
        </div>
        """,
        year=2025,
    )

    assert records == [
        {
            "source_id": "119235",
            "title": "A Current NeurIPS Paper",
            "authors": [
                {"name": "Alice Example", "affiliations": []},
                {"name": "Bob Example", "affiliations": []},
            ],
            "year": 2025,
            "url": "https://neurips.cc/virtual/2025/poster/119235",
            "track": "Poster",
        }
    ]


@patch("openpaper.publications._request_text")
def test_neurips_unpublished_shell_is_not_an_error(request_text) -> None:
    request_text.return_value = "<h1>NeurIPS 2026 Accepted Papers</h1>"

    records, errors, status = fetch_neurips_schedule_records(
        _neurips_source(),
        year=2026,
    )

    assert records == []
    assert errors == []
    assert status == "not_available"


@patch("openpaper.publications._request_text")
def test_neurips_card_markup_regression_is_an_error(request_text) -> None:
    request_text.return_value = '<div id="maincard_broken"></div>'

    records, errors, status = fetch_neurips_schedule_records(
        _neurips_source(),
        year=2026,
    )

    assert records == []
    assert status == "error"
    assert "could not parse" in errors[0]["error"].casefold()


def test_provisional_paper_is_reconciled_when_dblp_arrives(
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    upsert_sqlite(database, [])
    records = parse_usenix_accepted_papers(
        USENIX_HTML,
        base_url=(
            "https://www.usenix.org/conference/"
            "usenixsecurity26/cycle1-accepted-papers"
        ),
        year=2026,
    )

    ingest_report = ingest_prepublication_records(
        database,
        venue=_usenix_venue(),
        year=2026,
        source="usenix_prepublication",
        records=records,
    )

    connection = sqlite3.connect(database)
    provisional = connection.execute(
        """
        SELECT dblp_key, paper_id, publication_status, abstract,
               author_names, affiliation_source
        FROM papers
        """
    ).fetchone()
    connection.close()
    assert ingest_report["inserted"] == 1
    assert provisional[0].startswith("local/op_")
    assert provisional[2:] == (
        "provisional",
        "An official abstract.",
        "Alice Example, Bob Example, Carol Example",
        "usenix_prepublication",
    )

    dblp_report = upsert_sqlite(database, [_dblp_record()])

    connection = sqlite3.connect(database)
    paper = connection.execute(
        """
        SELECT dblp_key, paper_id, dblp_record_key,
               publication_status, abstract, abstract_source
        FROM papers
        """
    ).fetchone()
    external_sources = connection.execute(
        """
        SELECT source, external_id
        FROM paper_external_ids
        ORDER BY source
        """
    ).fetchall()
    author_children = connection.execute(
        """
        SELECT DISTINCT dblp_key
        FROM paper_authors
        """
    ).fetchall()
    connection.close()

    assert dblp_report["inserted_keys"] == []
    assert len(dblp_report["reconciled"]) == 1
    assert paper == (
        "conf/uss/Example26",
        provisional[1],
        "conf/uss/Example26",
        "published",
        "An official abstract.",
        "usenix_prepublication",
    )
    assert external_sources == [
        ("canonical_url", "usenix.org/conference/usenixsecurity26/presentation/example"),
        ("dblp", "conf/uss/Example26"),
        (
            "usenix_prepublication",
            "conference/usenixsecurity26/presentation/example",
        ),
    ]
    assert author_children == [("conf/uss/Example26",)]


def test_official_affiliations_map_to_existing_dblp_authors(
    tmp_path: Path,
) -> None:
    database = tmp_path / "openpaper.sqlite3"
    record = _dblp_record()
    upsert_sqlite(database, [record])
    upsert_authors(
        database,
        {
            str(record["dblp_key"]): [
                {
                    "position": 1,
                    "name": "Alice Example 0001",
                    "dblp_pid": "1/1111",
                    "orcid": None,
                },
                {
                    "position": 2,
                    "name": "Bob Example",
                    "dblp_pid": "2/2222",
                    "orcid": None,
                },
                {
                    "position": 3,
                    "name": "Carol Example",
                    "dblp_pid": "3/3333",
                    "orcid": None,
                },
            ]
        },
    )
    records = parse_usenix_accepted_papers(
        USENIX_HTML,
        base_url=(
            "https://www.usenix.org/conference/"
            "usenixsecurity26/cycle1-accepted-papers"
        ),
        year=2026,
    )

    report = ingest_prepublication_records(
        database,
        venue=_usenix_venue(),
        year=2026,
        source="usenix_prepublication",
        records=records,
    )

    connection = sqlite3.connect(database)
    affiliations = connection.execute(
        """
        SELECT author_position, display_name
        FROM paper_author_affiliations
        ORDER BY author_position, affiliation_position
        """
    ).fetchall()
    affiliation_source = connection.execute(
        "SELECT affiliation_source FROM papers"
    ).fetchone()[0]
    connection.close()

    assert report["matched_published"] == 1
    assert affiliations == [
        (1, "Example University"),
        (1, "Example Labs"),
        (2, "Example University"),
        (2, "Example Labs"),
        (3, "Another University"),
    ]
    assert affiliation_source == "usenix_prepublication"


def test_proceedings_index_only_accepts_paper_abstract_links() -> None:
    records = parse_proceedings_index(
        """
        <a title="paper title"
           href="/paper/2026/hash/abc-Abstract-Conference.html">
          A Main Paper
        </a>
        <span class="paper-authors">Alice Example, Bob Example</span>
        <a href="/workshops/accepted">Workshop announcement</a>
        """,
        base_url="https://papers.example/paper/2026",
        year=2026,
    )

    assert records == [
        {
            "source_id": (
                "paper/2026/hash/abc-Abstract-Conference.html"
            ),
            "title": "A Main Paper",
            "authors": [
                {"name": "Alice Example", "affiliations": []},
                {"name": "Bob Example", "affiliations": []},
            ],
            "year": 2026,
            "url": (
                "https://papers.example/paper/2026/hash/"
                "abc-Abstract-Conference.html"
            ),
            "track": "Conference",
        }
    ]


def test_aaai_ojs_discovers_tracks_and_parses_articles() -> None:
    links = parse_aaai_issue_links(
        """
        <a class="title" href="/AAAI/issue/view/1">
          AAAI-26 Technical Tracks 1
        </a>
        <a class="title" href="/AAAI/issue/view/2">
          IAAI-26 Deployed Papers
        </a>
        <a class="title" href="/AAAI/issue/view/3">
          AAAI-26 Student Abstracts
        </a>
        """,
        base_url="https://ojs.aaai.org/index.php/AAAI/issue/archive",
        year=2026,
    )
    assert links == {
        "https://ojs.aaai.org/AAAI/issue/view/1": (
            "AAAI-26 Technical Tracks 1"
        ),
        "https://ojs.aaai.org/AAAI/issue/view/2": "IAAI-26 Deployed Papers",
        "https://ojs.aaai.org/AAAI/issue/view/3": "AAAI-26 Student Abstracts",
    }

    records = parse_ojs_issue(
        """
        <div class="obj_article_summary">
          <h3 class="title">
            <a id="article-42" href="/AAAI/article/view/42">
              A Technical Paper
            </a>
          </h3>
          <div class="authors">Alice Example, Bob Example</div>
          <a class="obj_galley_link pdf"
             href="/AAAI/article/view/42/99">PDF</a>
        </div>
        """,
        base_url="https://ojs.aaai.org/AAAI/issue/view/1",
        year=2026,
        track="AAAI-26 Technical Tracks 1",
    )
    assert records[0]["title"] == "A Technical Paper"
    assert [author["name"] for author in records[0]["authors"]] == [
        "Alice Example",
        "Bob Example",
    ]


def test_security_accepted_page_parsers_preserve_affiliations() -> None:
    sp = parse_ieee_sp_accepted_papers(
        """
        <div class="list-group-item">
          <b><a href="#collapse-7">An S&amp;P Paper</a></b><br />
          <div class="collapse authorlist">
            Alice<sup>1,2</sup>, Bob<sup>2</sup><br />
            <sup>1</sup>: Example University,
            <sup>2</sup>: Example Labs
          </div>
        </div>
        """,
        base_url="https://sp2026.ieee-security.org/accepted-papers.html",
        year=2026,
    )
    assert sp[0]["authors"] == [
        {
            "name": "Alice",
            "affiliations": ["Example University", "Example Labs"],
        },
        {"name": "Bob", "affiliations": ["Example Labs"]},
    ]

    ndss = parse_ndss_accepted_papers(
        """
        <div class="pt-cv-content-item" data-pid="8">
          <h2 class="pt-cv-title">
            <a href="/ndss-paper/example/">An NDSS Paper</a>
          </h2>
          <div class="pt-cv-ctf-display_authors">
            <p>Alice (Example University), Bob (Example Labs)</p>
          </div>
        </div>
        """,
        base_url="https://www.ndss-symposium.org/ndss2026/",
        year=2026,
    )
    assert [author["name"] for author in ndss[0]["authors"]] == [
        "Alice",
        "Bob",
    ]


def test_ccs_json_strips_submission_number_and_extracts_doi() -> None:
    records = parse_ccs_accepted_papers(
        """
        {
          "firstCycle": [{
            "title": "(#18) A CCS Paper",
            "authors": [{
              "name": "Alice",
              "affiliation": "Example University"
            }],
            "url": "https://dl.acm.org/doi/10.1145/123.456"
          }],
          "secondCycle": []
        }
        """,
        base_url="https://www.sigsac.org/accepted-papers.json",
        year=2026,
    )
    assert records[0]["title"] == "A CCS Paper"
    assert records[0]["doi"] == "10.1145/123.456"
    assert records[0]["track"] == "First Cycle"


def test_architecture_program_ignores_sessions_and_groups_authors() -> None:
    records = parse_architecture_program(
        """
        <div class="panel panel-session panel-paper">
          <div class="paper">
            <div class="paper-title">A Main Architecture Paper</div>
            <div class="paper-authors">
              Alice, Bob (Example University); Carol (Example Labs)
            </div>
          </div>
        </div>
        <h4 class="panel-title">Keynote: Not a paper</h4>
        """,
        base_url="https://conference.example/program/",
        year=2026,
    )
    assert len(records) == 1
    assert records[0]["authors"] == [
        {"name": "Alice", "affiliations": ["Example University"]},
        {"name": "Bob", "affiliations": ["Example University"]},
        {"name": "Carol", "affiliations": ["Example Labs"]},
    ]


def test_researchr_parser_excludes_non_main_tracks() -> None:
    text = """
    <table>
      <tr data-slot-id="main-slot">
        <td><div class="event-type">Talk</div>
          <span data-facet-track="HPCA Main Conference"></span>
          <strong><a data-event-modal="main-paper">A Main Paper</a></strong>
          <div class="prog-track">Main Conference</div>
          <div class="performers">
            <a class="navigate">Alice</a>
            <span class="prog-aff">Example University</span>
            <a class="navigate">Bob</a>
            <span class="prog-aff">Another University</span>
          </div>
        </td>
      </tr>
      <tr data-slot-id="industry-slot">
        <td><div class="event-type">Talk</div>
          <span data-facet-track="HPCA Industry Track"></span>
          <a data-event-modal="industry-paper">An Industry Talk</a>
          <div class="prog-track">Industry Track</div>
        </td>
      </tr>
    </table>
    """
    records = parse_researchr_main_track(
        text,
        base_url="https://2026.hpca-conf.org/track/main",
        year=2026,
    )

    assert len(records) == 1
    assert records[0]["source_id"] == "main-paper"
    assert records[0]["authors"] == [
        {"name": "Alice", "affiliations": ["Example University"]},
        {"name": "Bob", "affiliations": ["Another University"]},
    ]
