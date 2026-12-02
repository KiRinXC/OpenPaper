import gzip
import json
import sqlite3
from pathlib import Path

import pytest

from openpaper.admission import remove_paper
from openpaper.catalog import resolve_paper_id
from openpaper.dblp import upsert_sqlite, upsert_authors
from openpaper.favorites import set_favorite
from openpaper.paper_only import clean_library
from openpaper.publications import ingest_prepublication_records
from openpaper.search import get_paper, search_papers
from openpaper.venues import load_venue_config
from test_catalog import database, fixture_record
from test_publications import _usenix_venue, CONFIG_PATH


@pytest.mark.parametrize("kind", ["invited_talk", "keynote", "award_discussion", "student_abstract",
                                 "journal_presentation", "doctoral_abstract", "undergraduate_abstract",
                                 "demo", "new_faculty", "senior_presentation", "emerging_trend", "unclassified"])
def test_official_non_main_paper_records_are_not_inserted(tmp_path, kind):
    path = database(tmp_path, [])
    result = ingest_prepublication_records(path, venue=_usenix_venue(), year=2026, source="official",
        records=[{"source_id": "event-1", "title": "A scheduled item", "record_type": kind,
                  "abstract": "This content must not enter the article table.", "authors": ["A Speaker"]}])
    assert result["rejected"] == 1 and result["inserted"] == 0
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM paper_authors").fetchone()[0] == 0


def test_authoritative_ojs_section_removes_an_initially_misclassified_dblp_row(tmp_path):
    record = fixture_record("conf/aaai/Example26", "A student project", venue="AAAI", doi="10.1609/AAAI.V40I48.99999")
    path = database(tmp_path, [record])
    _, venues = load_venue_config(CONFIG_PATH)
    venue = next(v for v in venues if v.acronym == "AAAI")
    result = ingest_prepublication_records(path, venue=venue, year=2026, source="aaai_ojs", records=[{
        "source_id": "index.php/AAAI/article/view/99999", "title": record["title"],
        "url": "https://ojs.aaai.org/index.php/AAAI/article/view/99999", "record_type": "student_abstract",
    }])
    assert result["rejected"] == 1
    assert get_paper(path, record["dblp_key"]) is None
    archived = list((path.parent / "excluded-records").glob("*.json.gz"))
    assert len(archived) == 1
    assert json.loads(gzip.decompress(archived[0].read_bytes()))["paper"]["title"] == record["title"]
    # Both the obsolete key and a renamed DBLP key with the same DOI are blocked.
    replay = upsert_sqlite(path, [record, {**record, "dblp_key": "conf/aaai/Example26a"}])
    assert len(replay["rejected_keys"]) == 2
    upsert_authors(path, {record["dblp_key"]: []})
    assert search_papers(path)["total"] == 0


def test_cleanup_archives_rows_and_keeps_real_papers_favorites_and_identity(tmp_path):
    records = [fixture_record("r", "Research"), fixture_record("p", "Position: An argument"),
               fixture_record("talk", "An unmarked event"), fixture_record("side", "Another conference", venue="IAAI")]
    path = database(tmp_path, records)
    with sqlite3.connect(path) as connection:
        keep = resolve_paper_id(connection, "r")
        drop = resolve_paper_id(connection, "talk")
        connection.execute("UPDATE papers SET record_type='invited_talk' WHERE paper_id=?", (drop,))
    set_favorite(path, keep, favorite=True)
    report = clean_library(path, CONFIG_PATH, tmp_path / "archive")
    assert report["before"]["papers"] == 4 and report["after"]["papers"] == 2
    assert report["after"]["favorites"] == 1
    assert report["reasons"] == {"invited_talk": 1, "conference_not_selected": 1}
    assert get_paper(path, keep)["paper_id"] == keep and get_paper(path, drop) is None
    assert len(list((tmp_path / "archive").glob("*.json.gz"))) == 2
    assert not clean_library(path, CONFIG_PATH, tmp_path / "archive")["removed"]
    upsert_sqlite(path, records)
    assert search_papers(path)["total"] == 2


def test_removal_rolls_back_database_changes_on_failure(tmp_path):
    path = database(tmp_path, [fixture_record("r", "Research")])
    with sqlite3.connect(path) as connection:
        paper_id = resolve_paper_id(connection, "r")
        with pytest.raises(RuntimeError):
            with connection:
                connection.execute("BEGIN")
                remove_paper(connection, paper_id, "test", archive_directory=tmp_path / "archive")
                raise RuntimeError("simulated failure")
        assert connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM ingestion_exclusions").fetchone()[0] == 0


def test_a_non_paper_with_same_title_cannot_remove_a_real_paper(tmp_path):
    path = database(tmp_path, [fixture_record("r", "Same title")])
    result = ingest_prepublication_records(path, venue=_usenix_venue(), year=2026, source="official", records=[{
        "source_id": "separate-talk", "title": "Same title", "record_type": "invited_talk",
    }])
    assert result["rejected"] == 1 and search_papers(path)["total"] == 1


def test_position_title_does_not_admit_an_associated_workshop(tmp_path):
    record = fixture_record("conf/uss/WorkshopPosition26", "Position: A workshop proposal",
                            is_in_scope=0, scope_reason="associated_proceedings",
                            toc_url="https://dblp.org/db/conf/uss/uss2026w1")
    path = database(tmp_path, [record])
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 0
