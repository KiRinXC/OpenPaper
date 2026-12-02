import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from openpaper.catalog import CatalogError, merge_papers, resolve_paper_id, set_classification, register_presentation
from openpaper.catalog_repair import validate
from openpaper.dblp import upsert_sqlite, upsert_authors, classify_paper_scope
from openpaper.favorites import set_favorite
from openpaper.publications import ingest_prepublication_records, miniconf_classification, parse_ojs_issue, parse_usenix_accepted_papers, enrich_miniconf_records, PublicationSourceError
from openpaper.search import ensure_search_schema, search_papers, get_paper, get_favorite_papers, get_random_paper, get_search_facets, SearchError
from test_publications import _dblp_record, _usenix_venue, USENIX_HTML, CONFIG_PATH


def database(tmp_path, records):
    path = tmp_path / "papers.sqlite3"
    upsert_sqlite(path,records)
    ingest_prepublication_records(path,venue=_usenix_venue(),year=2026,source="fixture",records=[])
    ensure_search_schema(path)
    return path


def fixture_record(key, title, **kwargs):
    return {**_dblp_record(),"dblp_key":key,"title":title,"doi":None,"document_url":None,**kwargs}


def pair(tmp_path):
    records=[fixture_record("conf/example/Old25","Versioned security paper",year=2025,publication_year=2025,event_year=2025,doi="10.1234/same"),fixture_record("conf/example/New26","Versioned security paper revised",doi="10.1234/same")]
    path=database(tmp_path,records)
    upsert_authors(path,{r["dblp_key"]:[{"position":1,"name":"Alice Example","dblp_pid":"alice","orcid":None}] for r in records})
    with sqlite3.connect(path) as c:
        keep=resolve_paper_id(c,records[0]["dblp_key"])
        drop=resolve_paper_id(c,records[1]["dblp_key"])
        c.execute("UPDATE papers SET abstract='Recovered unique abstract',abstract_status='found',abstract_source='official' WHERE paper_id=?",(drop,))
        c.execute("INSERT INTO paper_external_ids VALUES (?, 'official','old-event','https://example.test/event','2026','2026')",(drop,))
    set_favorite(path,drop,favorite=True)
    return path,keep,drop,records


def test_merge_preserves_favorites_abstracts_aliases_and_cross_year_then_replay(tmp_path):
    path,keep,drop,records=pair(tmp_path)
    with sqlite3.connect(path) as c:
        c.execute("BEGIN")
        result=merge_papers(c,keep,drop,reason="reviewed same DOI",evidence={"doi":"10.1234/same"})
        assert result["abstract_recovered"]
        validate(c)
    assert get_paper(path,drop)["paper_id"]==keep
    assert get_paper(path,records[1]["dblp_key"])["abstract"]=="Recovered unique abstract"
    assert get_favorite_papers(path)["items"][0]["paper_id"]==keep
    assert search_papers(path,year=2026)["total"]==0
    assert search_papers(path,year=2026,year_basis="presentation")["total"]==1
    assert {p["year"] for p in get_paper(path,keep)["presentations"]}=={2025,2026}
    upsert_sqlite(path,records)
    upsert_authors(path,{records[1]["dblp_key"]:[]})
    r=ingest_prepublication_records(path,venue=_usenix_venue(),year=2026,source="official",records=[{"source_id":"old-event","title":"Replayed title", "year":2026}])
    assert r["matched_published"]==1
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]==1
        assert c.execute("SELECT COUNT(*) FROM paper_authors").fetchone()[0]==1
        assert json.loads(c.execute("SELECT removed_record_json FROM paper_merge_history").fetchone()[0])["paper_id"]==drop
        c.execute("BEGIN")
        assert merge_papers(c,keep,drop,reason="repeat",evidence={})["status"]=="already_merged"
    set_favorite(path,drop,favorite=False)
    assert get_favorite_papers(path)["total"]==0


def test_merge_failure_rolls_back_all_children_and_aliases(tmp_path):
    path,keep,drop,_=pair(tmp_path)
    with sqlite3.connect(path) as c:
        with pytest.raises(RuntimeError):
            with c:
                c.execute("BEGIN")
                merge_papers(c,keep,drop,reason="test",evidence={})
                raise RuntimeError("simulated failure")
        assert c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]==2
        assert c.execute("SELECT COUNT(*) FROM paper_merge_history").fetchone()[0]==0
        assert resolve_paper_id(c,drop)==drop
        assert c.execute("SELECT paper_id FROM favorites").fetchone()[0]==drop
        c.execute("UPDATE papers SET doi='10.1234/different' WHERE paper_id=?",(drop,))
        with pytest.raises(CatalogError,match="conflicting"):
            merge_papers(c,keep,drop,reason="test",evidence={})


def test_default_types_explicit_filters_and_favorite_retention(tmp_path):
    records=[fixture_record("r","Research example"),fixture_record("p","Position: Responsible research",is_in_scope=0,venue="ICML",toc_url="https://dblp.org/db/conf/icml/icml2025p",year=2025,publication_year=2025),fixture_record("s","A study (Student Abstract)"),fixture_record("j","A report (Journal Track)")]
    path=database(tmp_path,records)
    with sqlite3.connect(path) as c:
        pid=resolve_paper_id(c,"r")
        assert c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]==2
        c.execute("UPDATE papers SET abstract='Abstract',abstract_status='found'")
    assert search_papers(path)["total"]==2
    assert search_papers(path,content_type="all")["total"]==2
    with pytest.raises(SearchError):search_papers(path,content_type="student_abstract")
    assert get_paper(path,"s") is None and get_paper(path,"j") is None
    assert get_search_facets(path)["total_papers"]==2
    assert get_search_facets(path,content_type="all")["total_papers"]==2
    assert get_random_paper(path)["record_type"] in {"research","position"}
    set_favorite(path,pid,favorite=True)
    assert get_favorite_papers(path)["total"]==1
    with pytest.raises(SearchError):search_papers(path,content_type="bad' OR 1=1")


def test_authoritative_classification_survives_dblp_and_scope_reclassification(tmp_path):
    r=fixture_record("k","A keynote without a title marker")
    path=database(tmp_path,[r])
    with sqlite3.connect(path) as c:
        pid=resolve_paper_id(c,"k")
        set_classification(c,pid,{"record_type":"keynote","venue":"IAAI","venue_name":"IAAI"},priority=100,source_url="https://example.test/program")
    upsert_sqlite(path,[r])
    classify_paper_scope(CONFIG_PATH,path)
    paper=get_paper(path,pid)
    assert paper is None
    assert search_papers(path)["total"]==0
    with pytest.raises(SearchError):search_papers(path,content_type="keynote")
    upsert_sqlite(path,[r])
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]==0
        assert c.execute("SELECT reason FROM ingestion_exclusions WHERE source='dblp' AND external_id='k'").fetchone()[0]=="keynote"


@pytest.mark.parametrize("group,expected",[("ICML.cc/2027/Conference","research"),("ICML.cc/2027/Position_Paper_Track","position"),("TMLR-2027","journal_presentation"),("ANN-STATS-2027","journal_presentation"),("https://api.github.com/repos/JmlrOrg/v27","journal_presentation"),("new_unknown_track","unclassified")])
def test_miniconf_uses_submission_group_not_poster(group,expected):
    assert miniconf_classification({"sourceurl":group,"eventtype":"Poster"})["record_type"]==expected


def test_ojs_section_venue_and_student_track():
    def article(n):return f'<div class="obj_article_summary"><a id="article-{n}" href="/article/view/{n}">A paper {n}</a></div>'
    html='<h2>IAAI Technical Track on Emerging Applications</h2>'+article(1)+'<h2>AAAI Student Abstract and Poster Program</h2>'+article(2)
    records=parse_ojs_issue(html,base_url="https://ojs.aaai.org/",year=2026,track="Mixed issue")
    assert records[0]["venue"]=="IAAI" and records[0]["record_type"]=="research"
    assert records[1]["venue"]=="AAAI" and records[1]["record_type"]=="student_abstract"


def test_usenix_invited_and_historical_award_are_not_research():
    invited=USENIX_HTML.replace("field-name-field-paper-people-text","field-name-field-presented-by")
    award=USENIX_HTML.replace("/presentation/example","/presentation/tot-discussion")
    for html,kind in [(invited,"invited_talk"),(award,"award_discussion")]:
        assert parse_usenix_accepted_papers(html,base_url="https://www.usenix.org/",year=2026)[0]["record_type"]==kind


def test_unconfirmed_title_revision_is_queued_not_inserted(tmp_path):
    path=database(tmp_path,[fixture_record("r","Efficient verification of secure distributed execution systems")])
    report=ingest_prepublication_records(path,venue=_usenix_venue(),year=2026,source="official",records=[{"source_id":"new","title":"Efficient verification of secure distributed execution system"}])
    assert report["review"]==1 and report["inserted"]==0
    with sqlite3.connect(path) as c:assert c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]==1


def test_schedule_refresh_without_affiliations_keeps_previous_enrichment(tmp_path):
    path=database(tmp_path,[])
    records=parse_usenix_accepted_papers(USENIX_HTML,base_url="https://www.usenix.org/",year=2026)
    ingest=lambda rows:ingest_prepublication_records(path,venue=_usenix_venue(),year=2026,source="official",records=rows)
    ingest(records)
    with sqlite3.connect(path) as c:
        before=c.execute("SELECT author_position,display_name FROM paper_author_affiliations ORDER BY 1,2").fetchall()
    for author in records[0]["authors"]:author["affiliations"]=[]
    ingest(records)
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT author_position,display_name FROM paper_author_affiliations ORDER BY 1,2").fetchall()==before


def test_official_batch_rolls_back_after_affiliation_changes(tmp_path):
    path=database(tmp_path,[])
    records=parse_usenix_accepted_papers(USENIX_HTML,base_url="https://www.usenix.org/",year=2026)
    records.append({"source_id":"bad-year","title":"Another paper","year":"invalid"})
    from openpaper.publications import PublicationSourceError
    with pytest.raises(PublicationSourceError):
        ingest_prepublication_records(path,venue=_usenix_venue(),year=2026,source="official",records=records)
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]==0
        assert c.execute("SELECT COUNT(*) FROM paper_authors").fetchone()[0]==0
        assert c.execute("SELECT COUNT(*) FROM paper_author_affiliations").fetchone()[0]==0


def test_dblp_without_track_preserves_known_position_type(tmp_path):
    record=fixture_record("position-without-prefix","A position paper with an ordinary title")
    path=database(tmp_path,[record])
    with sqlite3.connect(path) as c:
        c.execute("UPDATE papers SET track='Position Paper',record_type='position'")
    upsert_sqlite(path,[record])
    assert get_paper(path,record["dblp_key"])["record_type"]=="position"


def test_provisional_scope_and_type_survive_missing_dblp_and_track_metadata(tmp_path):
    path=database(tmp_path,[])
    record={"source_id":"accepted","title":"An officially accepted research paper"}
    ingest=lambda r:ingest_prepublication_records(path,venue=_usenix_venue(),year=2026,source="official",records=[r])
    ingest(record)
    with sqlite3.connect(path) as c:c.execute("DELETE FROM paper_classifications")
    ingest({**record,"record_type":"unclassified"})
    classify_paper_scope(CONFIG_PATH,path)
    assert search_papers(path)["total"]==1
    assert search_papers(path)["items"][0]["record_type"]=="research"
