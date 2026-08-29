from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openpaper.venues import (
    ConfigError,
    build_dblp_venue_links,
    canonicalize_venue_acronym,
    generate_dblp_venue_links,
    load_venue_config,
)


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "venues.json"


class VenueConfigTests(unittest.TestCase):
    def test_acronym_canonicalization_handles_spaces_and_case(self) -> None:
        choices = ("CCS", "NeurIPS", "USENIX Security")

        self.assertEqual(
            canonicalize_venue_acronym(" usenix security ", choices),
            "USENIX Security",
        )
        self.assertEqual(
            canonicalize_venue_acronym("NEURIPS", choices),
            "NeurIPS",
        )
        self.assertIsNone(
            canonicalize_venue_acronym("unknown", choices)
        )

    def test_default_config_has_expected_twelve_venues(self) -> None:
        schema_version, venues = load_venue_config(CONFIG_PATH)

        self.assertEqual(schema_version, 2)
        self.assertEqual(len(venues), 12)
        self.assertEqual(
            {venue.acronym for venue in venues},
            {
                "NeurIPS",
                "ICML",
                "ICLR",
                "AAAI",
                "S&P",
                "CCS",
                "USENIX Security",
                "NDSS",
                "ISCA",
                "MICRO",
                "HPCA",
                "ASPLOS",
            },
        )
        usenix = next(
            venue
            for venue in venues
            if venue.acronym == "USENIX Security"
        )
        self.assertEqual(
            usenix.prepublication_sources[0].render_urls(2026)[0],
            (
                "https://www.usenix.org/conference/"
                "usenixsecurity26/technical-sessions"
            ),
        )
        neurips = next(
            venue for venue in venues if venue.acronym == "NeurIPS"
        )
        self.assertEqual(
            neurips.prepublication_sources[0].render_urls(2026)[0],
            "https://neurips.cc/Conferences/2026/AcceptedPapersInitial",
        )
        self.assertEqual(
            neurips.prepublication_sources[0].adapter,
            "neurips_schedule",
        )
        ccs = next(venue for venue in venues if venue.acronym == "CCS")
        self.assertEqual(
            ccs.prepublication_sources[0].adapter,
            "ccs_accepted_papers_html",
        )
        self.assertEqual(
            ccs.prepublication_sources[0].render_urls(2026)[0],
            "https://www.sigsac.org/ccs/CCS2026/program/accepted-papers.html",
        )
        icml = next(venue for venue in venues if venue.acronym == "ICML")
        self.assertEqual(
            icml.prepublication_sources[0].adapter,
            "icml_schedule",
        )
        self.assertEqual(
            icml.prepublication_sources[0].render_urls(2026),
            (
                "https://icml.cc/Conferences/2026/Schedule?type=Poster",
                "https://icml.cc/static/virtual/data/icml-2026-abstracts.json",
            ),
        )
        self.assertTrue(
            all(venue.prepublication_sources for venue in venues)
        )
        self.assertEqual(
            {
                source.adapter
                for venue in venues
                for source in venue.prepublication_sources
            },
            {
                "aaai_ojs",
                "architecture_program",
                "ccs_accepted_papers_html",
                "ieee_sp_accepted_papers",
                "ndss_accepted_papers",
                "neurips_schedule",
                "icml_schedule",
                "proceedings_index",
                "researchr_main_track",
                "usenix_accepted_papers",
            },
        )
        micro = next(
            venue for venue in venues if venue.acronym == "MICRO"
        )
        self.assertEqual(
            micro.prepublication_sources[0].render_urls(2026)[0],
            "https://www.microarch.org/micro59/program/",
        )

    def test_irregular_dblp_slugs_generate_canonical_links(self) -> None:
        result = build_dblp_venue_links(CONFIG_PATH)
        records = {record["acronym"]: record for record in result["venues"]}

        self.assertEqual(records["NeurIPS"]["dblp_slug"], "nips")
        self.assertEqual(
            records["S&P"]["dblp_stream_url"],
            "https://dblp.org/streams/conf/sp",
        )
        self.assertEqual(
            records["USENIX Security"]["dblp_index_url"],
            "https://dblp.org/db/conf/uss/index.html",
        )

    def test_main_toc_patterns_exclude_associated_proceedings(self) -> None:
        _, venues = load_venue_config(CONFIG_PATH)
        by_acronym = {venue.acronym: venue for venue in venues}

        self.assertTrue(
            by_acronym["USENIX Security"].is_in_scope(
                "https://dblp.org/db/conf/uss/uss2024",
                2024,
            )
        )
        self.assertFalse(
            by_acronym["USENIX Security"].is_in_scope(
                "https://dblp.org/db/conf/soups/soups2024",
                2024,
            )
        )
        self.assertTrue(
            by_acronym["NeurIPS"].is_in_scope(
                "https://dblp.org/db/conf/nips/neurips2021db",
                2021,
            )
        )
        self.assertFalse(
            by_acronym["NeurIPS"].is_in_scope(
                "https://dblp.org/db/conf/nips/demo2021x",
                2021,
            )
        )
        self.assertTrue(
            by_acronym["ASPLOS"].is_in_scope(
                "https://dblp.org/db/conf/asplos/asplos2024-3",
                2024,
            )
        )

    def test_generator_writes_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "nested" / "venues.json"
            expected = generate_dblp_venue_links(CONFIG_PATH, output)
            actual = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(actual, expected)

    def test_duplicate_acronym_is_rejected(self) -> None:
        duplicate_config = {
            "schema_version": 1,
            "venues": [
                {
                    "acronym": "TEST",
                    "name": "First",
                    "area": "ai",
                    "tier": "core",
                    "dblp_slug": "first",
                },
                {
                    "acronym": "test",
                    "name": "Second",
                    "area": "security",
                    "tier": "core",
                    "dblp_slug": "second",
                },
            ],
        }

        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory) / "venues.json"
            config.write_text(json.dumps(duplicate_config), encoding="utf-8")

            with self.assertRaisesRegex(ConfigError, "duplicate venue acronym"):
                load_venue_config(config)


if __name__ == "__main__":
    unittest.main()
