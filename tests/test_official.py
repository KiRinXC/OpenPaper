from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpaper.abstracts import apply_official_records
from openpaper.dblp import upsert_sqlite
from openpaper.official import (
    _is_neurips_abstract_url,
    collect_official_abstracts,
    discover_pmlr_volumes,
    fetch_proceedings_page_record,
    fetch_openreview_iclr_records,
    fetch_pmlr_icml_records,
    fetch_neurips_page_record,
    parse_abstract_links,
    parse_abstract_link_records,
    parse_bibtex,
    parse_proceedings_page,
)


SAMPLE_BIBTEX = r"""
@InProceedings{pmlr-v235-example24a,
  title = {A {Nested} Example},
  author = {Author, First and Author, Second},
  year = {2024},
  url = {https://proceedings.mlr.press/v235/example24a.html},
  abstract = {A multiline abstract with {nested braces}.
    It has a second sentence.}
}
"""

SAMPLE_PROCEEDINGS_HTML = """
<html><head>
<meta name="citation_title" content="A Proceedings Paper">
<meta name="citation_doi" content="10.1234/example">
<meta name="citation_pdf_url" content="https://example.test/paper.pdf">
</head><body>
<h1 class="paper-title">A Proceedings Paper</h1>
<span class="paper-track">Main Conference Track</span>
<p class="paper-abstract"><p>An <em>official</em> abstract.</p></p>
</body></html>
"""

SAMPLE_ICML_VIRTUAL_HTML = """
<html><body>
<h1 class="event-title">An ICML Virtual Paper</h1>
<div class="event-organizers">Alice Example \u22c5 Bob Example</div>
<div class="abstract-section">
  <h3 class="abstract-header">Abstract</h3>
  <div class="abstract-content">
    <div class="abstract-text collapsed" id="abstractText">
      <div class="abstract-text-inner">
        <p>An <em>official</em> ICML abstract.</p>
      </div>
    </div>
  </div>
</div>
</body></html>
"""


def paper_record() -> dict[str, object]:
    return {
        "dblp_key": "conf/icml/Example24",
        "title": "A Nested Example.",
        "venue": "ICML",
        "venue_name": "International Conference on Machine Learning",
        "area": "ai",
        "tier": "core",
        "year": 2024,
        "publication_year": 2024,
        "event_year": 2024,
        "doi": None,
        "dblp_url": "https://dblp.org/rec/conf/icml/Example24",
        "toc_url": "https://dblp.org/db/conf/icml/icml2024",
        "document_url": "https://proceedings.mlr.press/v235/example24a.html",
        "abstract": None,
        "abstract_source": None,
        "metadata_source": "dblp",
    }


class OfficialSourceTests(unittest.TestCase):
    @patch("openpaper.official.enrich_official_scope")
    def test_collection_canonicalizes_mixed_case_venue(
        self,
        enrich_scope,
    ) -> None:
        enrich_scope.return_value = []

        report = collect_official_abstracts(
            Path("unused.sqlite3"),
            venue="usenix security",
            from_year=2024,
            to_year=2024,
        )

        self.assertEqual(report["venue"], "USENIX Security")
        self.assertEqual(
            enrich_scope.call_args.kwargs["venue"],
            "USENIX Security",
        )

    def test_bibtex_parser_handles_nested_multiline_values(self) -> None:
        entries = parse_bibtex(SAMPLE_BIBTEX)

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["key"], "pmlr-v235-example24a")
        self.assertIn(
            "nested braces",
            entries[0]["fields"]["abstract"],
        )

    @patch("openpaper.official._request_text")
    def test_pmlr_records_include_abstract_and_provenance(
        self,
        request_text,
    ) -> None:
        request_text.return_value = SAMPLE_BIBTEX

        records = fetch_pmlr_icml_records(2024)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["title"], "A Nested Example")
        self.assertEqual(records[0]["source_id"], "pmlr-v235-example24a")
        self.assertIn("second sentence", records[0]["abstract"])
        self.assertEqual(
            records[0]["authors"],
            [
                {"name": "First Author", "affiliations": []},
                {"name": "Second Author", "affiliations": []},
            ],
        )

    @patch("openpaper.official._request_text")
    def test_pmlr_duplicate_entries_are_collapsed(
        self,
        request_text,
    ) -> None:
        request_text.return_value = SAMPLE_BIBTEX + SAMPLE_BIBTEX

        records = fetch_pmlr_icml_records(2024)

        self.assertEqual(len(records), 1)

    def test_official_record_is_title_matched_and_persisted(self) -> None:
        official_record = {
            "source_id": "pmlr-v235-example24a",
            "title": "A Nested Example",
            "abstract": "The official abstract.",
            "year": 2024,
            "url": "https://proceedings.mlr.press/v235/example24a.html",
            "pdf_url": "https://example.test/paper.pdf",
            "doi": "10.1234/example",
            "track": "Main Conference Track",
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            upsert_sqlite(database, [paper_record()])

            report = apply_official_records(
                database,
                venue="ICML",
                year=2024,
                source="pmlr",
                records=[official_record],
            )
            connection = sqlite3.connect(database)
            actual = connection.execute(
                """
                SELECT abstract, abstract_source, match_method,
                       match_confidence, doi, doi_source, pdf_url, track
                FROM papers
                WHERE dblp_key = ?
                """,
                ("conf/icml/Example24",),
            ).fetchone()
            connection.close()

        self.assertEqual(report["found"], 1)
        self.assertEqual(
            actual,
            (
                "The official abstract.",
                "pmlr",
                "title_venue_year",
                1.0,
                "10.1234/example",
                "pmlr",
                "https://example.test/paper.pdf",
                "Main Conference Track",
            ),
        )

    def test_official_record_can_use_exact_proceedings_url(self) -> None:
        record = paper_record()
        record["title"] = "Coresets for Multiple ℓp Regression."
        official_record = {
            "source_id": "pmlr-v235-example24a",
            "title": "A differently titled publisher version",
            "abstract": "The official abstract.",
            "year": 2024,
            "url": record["document_url"],
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            upsert_sqlite(database, [record])

            report = apply_official_records(
                database,
                venue="ICML",
                year=2024,
                source="pmlr",
                records=[official_record],
            )
            connection = sqlite3.connect(database)
            actual = connection.execute(
                """
                SELECT abstract, match_method
                FROM papers
                WHERE dblp_key = ?
                """,
                ("conf/icml/Example24",),
            ).fetchone()
            connection.close()

        self.assertEqual(report["found"], 1)
        self.assertEqual(
            actual,
            ("The official abstract.", "official_url"),
        )

    def test_official_url_match_ignores_http_scheme(self) -> None:
        record = paper_record()
        record["title"] = "A title written differently by DBLP."
        record["document_url"] = (
            "http://proceedings.mlr.press/v235/example24a.html"
        )
        official_record = {
            "source_id": "pmlr-v235-example24a",
            "title": "The publisher title",
            "abstract": "The official abstract.",
            "year": 2024,
            "url": (
                "https://proceedings.mlr.press/v235/example24a.html"
            ),
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            upsert_sqlite(database, [record])

            report = apply_official_records(
                database,
                venue="ICML",
                year=2024,
                source="pmlr",
                records=[official_record],
            )

        self.assertEqual(report["found"], 1)

    def test_official_record_can_use_unique_fuzzy_title(self) -> None:
        record = paper_record()
        record["title"] = (
            "Federated Residual Low-Rank Adaptation of Large "
            "Language Models."
        )
        official_record = {
            "source_id": "publisher-record",
            "title": (
                "Federated Residual Low-Rank Adaption of Large "
                "Language Models"
            ),
            "abstract": "The official abstract.",
            "year": 2024,
            "url": "https://example.test/a-different-page",
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            upsert_sqlite(database, [record])

            report = apply_official_records(
                database,
                venue="ICML",
                year=2024,
                source="publisher",
                records=[official_record],
            )
            connection = sqlite3.connect(database)
            actual = connection.execute(
                """
                SELECT abstract, match_method
                FROM papers
                WHERE dblp_key = ?
                """,
                ("conf/icml/Example24",),
            ).fetchone()
            connection.close()

        self.assertEqual(report["found"], 1)
        self.assertEqual(
            actual,
            ("The official abstract.", "fuzzy_title_venue_year"),
        )

    def test_pmlr_volumes_are_discovered_from_document_urls(self) -> None:
        record = paper_record()
        record["document_url"] = (
            "https://proceedings.mlr.press/v292/example24a.html"
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = Path(temporary_directory) / "papers.sqlite3"
            upsert_sqlite(database, [record])

            volumes = discover_pmlr_volumes(
                database,
                venue="ICML",
                year=2024,
            )

        self.assertEqual(volumes, [235, 292])

    def test_modern_proceedings_page_parser(self) -> None:
        parsed = parse_proceedings_page(SAMPLE_PROCEEDINGS_HTML)

        self.assertEqual(parsed["title"], "A Proceedings Paper")
        self.assertEqual(parsed["abstract"], "An official abstract.")
        self.assertEqual(parsed["doi"], "10.1234/example")
        self.assertEqual(parsed["track"], "Main Conference Track")

    def test_icml_virtual_page_parser(self) -> None:
        parsed = parse_proceedings_page(SAMPLE_ICML_VIRTUAL_HTML)

        self.assertEqual(parsed["title"], "An ICML Virtual Paper")
        self.assertEqual(parsed["abstract"], "An official ICML abstract.")

    @patch("openpaper.official._request_text_with_retry")
    def test_icml_virtual_page_record_has_provenance(self, request_text) -> None:
        request_text.return_value = SAMPLE_ICML_VIRTUAL_HTML

        record = fetch_proceedings_page_record(
            "https://icml.cc/virtual/2026/poster/64468",
            year=2026,
            source="ICML virtual",
        )

        self.assertEqual(record["title"], "An ICML Virtual Paper")
        self.assertEqual(record["abstract"], "An official ICML abstract.")
        self.assertEqual(record["url"], "https://icml.cc/virtual/2026/poster/64468")
        self.assertEqual(record["year"], 2026)

    def test_legacy_proceedings_page_parser(self) -> None:
        parsed = parse_proceedings_page(
            """
            <meta name="citation_title" content="Legacy Paper">
            <h4>Authors</h4><p>First Author</p>
            <h4>Abstract</h4>
            <p><p>A legacy <b>abstract</b>.</p></p>
            """
        )

        self.assertEqual(parsed["title"], "Legacy Paper")
        self.assertEqual(parsed["abstract"], "A legacy abstract.")

    def test_ojs_dc_metadata_parser(self) -> None:
        parsed = parse_proceedings_page(
            """
            <meta name="DC.Title" content="An AAAI Paper">
            <meta name="DC.Description"
                  content="An official OJS abstract.">
            <meta name="citation_pdf_url"
                  content="https://example.test/paper.pdf">
            """
        )

        self.assertEqual(parsed["title"], "An AAAI Paper")
        self.assertEqual(
            parsed["abstract"],
            "An official OJS abstract.",
        )

    def test_usenix_page_parser(self) -> None:
        parsed = parse_proceedings_page(
            """
            <h1 id="page-title">A USENIX Paper</h1>
            <div class="field-name-field-paper-description">
              <p>The first paragraph.</p>
              <p>The second paragraph.</p>
            </div>
            """
        )

        self.assertEqual(parsed["title"], "A USENIX Paper")
        self.assertEqual(
            parsed["abstract"],
            "The first paragraph. The second paragraph.",
        )

    @patch("openpaper.official._request_text_with_retry")
    def test_neurips_page_record_has_provenance(self, request_text) -> None:
        request_text.return_value = SAMPLE_PROCEEDINGS_HTML

        record = fetch_neurips_page_record(
            (
                "http://papers.nips.cc/paper_files/paper/2024/hash/"
                "abc-Abstract-Conference.html"
            ),
            year=2024,
        )

        self.assertEqual(record["source_id"], "abc")
        self.assertEqual(record["doi"], "10.1234/example")
        self.assertTrue(record["url"].startswith("https://"))

    @patch("openpaper.official._request_text_with_retry")
    def test_neurips_virtual_page_is_accepted(self, request_text) -> None:
        request_text.return_value = SAMPLE_PROCEEDINGS_HTML
        url = "https://neurips.cc/virtual/2025/poster/119235"

        self.assertTrue(_is_neurips_abstract_url(url))
        record = fetch_neurips_page_record(url, year=2025)

        self.assertEqual(record["abstract"], "An official abstract.")
        self.assertEqual(record["url"], url)

    def test_abstract_links_are_absolute_and_deduplicated(self) -> None:
        links = parse_abstract_links(
            """
            <a href="/paper/hash/a-Abstract.html">first</a>
            <a href="/paper/hash/a-Abstract.html">duplicate</a>
            <a href="/paper/file/a-Paper.pdf">paper</a>
            """,
            base_url="https://example.test/papers/2024",
        )

        self.assertEqual(
            links,
            ["https://example.test/paper/hash/a-Abstract.html"],
        )

    def test_abstract_link_records_include_titles(self) -> None:
        records = parse_abstract_link_records(
            """
            <a href="/paper/hash/a-Abstract.html">
              PixArt-$\\alpha$: <em>Fast</em> Training
            </a>
            """,
            base_url="https://example.test/papers/2024",
        )

        self.assertEqual(
            records,
            [
                (
                    "https://example.test/paper/hash/a-Abstract.html",
                    r"PixArt-$\alpha$: Fast Training",
                )
            ],
        )

    @patch("openpaper.official._request_text_with_retry")
    def test_openreview_records_handle_v1_content(
        self,
        request_text,
    ) -> None:
        request_text.return_value = """
        {
          "count": 1,
          "notes": [{
            "id": "forum-id",
            "forum": "forum-id",
            "tmdate": 2,
            "content": {
              "title": "An ICLR Paper",
              "abstract": "The official abstract.",
              "pdf": "/pdf/example.pdf",
              "venue": "ICLR 2023"
            }
          }]
        }
        """

        records = fetch_openreview_iclr_records(2023)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["source_id"], "forum-id")
        self.assertEqual(
            records[0]["url"],
            "https://openreview.net/forum?id=forum-id",
        )
        self.assertEqual(
            records[0]["pdf_url"],
            "https://openreview.net/pdf/example.pdf",
        )


if __name__ == "__main__":
    unittest.main()
