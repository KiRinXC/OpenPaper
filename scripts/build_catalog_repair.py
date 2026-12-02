"""Build a reviewable repair manifest from the retained coverage audit evidence.

Usage: python scripts/build_catalog_repair.py AUDIT_DIR OUTPUT_JSON
This script reads only cached public metadata; it never accesses the live DB.
"""
from __future__ import annotations
import gzip
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openpaper.catalog import infer_type, person_identity, strong_url_identity, title_identity
from openpaper.publications import miniconf_classification


def build(root: Path) -> dict:
    def read(name):
        return json.loads((root / name).read_text(encoding="utf-8"))
    def jsonl(name):
        with gzip.open(root / name, "rt", encoding="utf-8") as f:
            return [json.loads(line) for line in f]
    def cached(url):
        key = hashlib.sha256(("GET" + url).encode()).hexdigest()[:24]
        return gzip.decompress((root / "raw" / (key + ".body.gz")).read_bytes())
    papers = {p["paper_id"]:p for p in jsonl("metadata.jsonl.gz")}
    external = jsonl("external_ids.jsonl.gz")
    external_by_paper = defaultdict(list)
    identity = {}
    for e in external:
        external_by_paper[e["paper_id"]].append(e)
        identity[e["source"],e["external_id"]] = e["paper_id"]
    corrections = {}
    appearances = []
    def classify(pid, values, source, evidence):
        p = papers[pid]
        corrections[pid] = {"paper_id":pid, "expected_key":p["dblp_key"], "values":values, "source_url":source, "evidence":evidence}

    # Persist historical marker-based types as well as the contemporary source evidence.
    for pid,p in papers.items():
        kind = infer_type(p["title"])
        if kind != "research":
            values = {"record_type":kind}
            if kind in {"position","student_abstract","journal_presentation"}:
                values.update(is_in_scope=1,scope_reason=kind)
            if kind == "journal_presentation":values["bibliographic_year"] = None
            classify(pid,values,p["dblp_url"] or p["document_url"],{"title_marker":p["title"]})

    for item in read("usenix-program-types-2026.json"):
        if item["has_presented_by"]:
            for p in item["database"]:
                classify(p["id"],{"record_type":"invited_talk"},"https://www.usenix.org"+item["url"],{"field":"field-name-field-presented-by"})
    classify("op_b4fc5703e42d2544440e48b9",{"record_type":"award_discussion","bibliographic_year":2016},"https://www.usenix.org/conference/usenixsecurity26/presentation/tot-discussion",{"original_publication_year":2016,"presentation_year":2026})
    for pid in ("op_475348a3a9eff786bb936f3f","op_2b397397860e602df3bd53ba","op_15099a9816a37923946e3ad4"):
        classify(pid,{"record_type":"keynote"},"https://www.asplos-conference.org/asplos2026/program/index.html",{"program_type":"keynote","doi":papers[pid]["doi"]})

    article_ids = defaultdict(set)
    for pid,p in papers.items():
        if p["venue"] == "AAAI" and p["year"] == 2026:
            if p["doi"]:article_ids[p["doi"].rsplit(".",1)[-1]].add(pid)
            for url in [p["document_url"],*[e["source_url"] for e in external_by_paper[pid]]]:
                if url and "/article/view/" in url:article_ids[url.rstrip("/").rsplit("/",1)[-1]].add(pid)
    for r in read("reference-aaai-2026.json")["records"]:
        section = r["section"]
        kind = infer_type(r["title"],section)
        values = {"record_type":kind,"is_in_scope":1,"scope_reason":kind if kind != "research" else "main_proceedings"}
        if section.startswith(("IAAI", "EAAI")):
            venue = section.split()[0]
            values.update(venue=venue,venue_name="Innovative Applications of Artificial Intelligence" if venue == "IAAI" else "Educational Advances in Artificial Intelligence",scope_reason="co_located_conference")
        if kind == "journal_presentation":values["bibliographic_year"] = None
        for pid in article_ids[r["url"].rsplit("/",1)[-1]]:
            classify(pid,values,r["source_url"],{"section":section,"article_url":r["url"]})
            appearances.append({"paper_id":pid,"venue":values.get("venue","AAAI"),"event_year":2026,"record_type":kind,"source":"aaai_ojs","external_id":r["url"].split("ojs.aaai.org/",1)[-1],"source_url":r["url"],"title":r["title"],"paper_url":r["url"]})

    for conference,source in (("icml","pmlr"),("neurips","neurips_proceedings")):
        url = f"https://{conference}.cc/static/virtual/data/{conference}-2026-orals-posters.json"
        for event in json.loads(cached(url))["results"]:
            pid = identity.get((source,str(event["id"])))
            if not pid:continue
            classification = miniconf_classification(event)
            kind = classification.pop("record_type")
            values = {"record_type":kind,"is_in_scope":1,"scope_reason":kind}
            if classification.get("publication_venue"):values["publication_venue"] = classification["publication_venue"]
            if kind == "journal_presentation":values["bibliographic_year"] = None
            classify(pid,values,url,{"event_id":event["id"],"submission_group":event.get("sourceurl"),"paper_url":event.get("paper_url")})
            appearances.append({"paper_id":pid,"venue":papers[pid]["venue"],"event_year":2026,"record_type":kind,"source":source,"external_id":str(event["id"]),"source_url":f"https://{conference}.cc"+event.get("virtualsite_url", ""),"title":event["name"],"paper_url":event.get("paper_url")})

    # Validate each reviewed pair against identifiers and independently displayed authors.
    from bs4 import BeautifulSoup
    hpca = BeautifulSoup(cached("https://2026.hpca-conf.org/track/hpca-2026-main-conference"),"html.parser")
    hpca_authors = {}
    for link in hpca.select("a[data-event-modal]"):
        cell = link.find_parent("td")
        if cell:hpca_authors[title_identity(link.get_text(" ",strip=True))] = [a.get_text(" ",strip=True) for a in cell.select(".performers a")]
    reviewed = read("duplicate_review_candidates.json")
    groups = read("reviewed_duplicate_groups_2026.json")
    for pair in read("cross_year_same_doi.json"):
        groups.append({"venue":"ASPLOS","paper_ids":[p["paper_id"] for p in pair],"evidence":"same DOI; distinct publication and presentation years","source_url":"https://www.asplos-conference.org/asplos2026/program/index.html"})
    current_keys = {p["dblp_key"] for p in jsonl("dblp-2026.jsonl.gz")}
    merges = []
    for group in groups:
        pair = [papers[pid] for pid in group["paper_ids"]]
        pair.sort(key=lambda p:(bool(p["dblp_record_key"]),p["dblp_key"] in current_keys,-p["year"],p["last_seen_at"]),reverse=True)
        keep,drop = pair
        dois = [str(p["doi"] or "").casefold() for p in pair]
        urls = [{strong_url_identity(u) for u in [p["document_url"],*[e["source_url"] for e in external_by_paper[p["paper_id"]]]] }-{None} for p in pair]
        authors = [{person_identity(a["name"]) for a in json.loads(p["authors_json"] or "[]")} for p in pair]
        official_authors = hpca_authors.get(title_identity(drop["title"]),[])
        matching = authors[0] & (authors[1] | {person_identity(n) for n in official_authors})
        review = next((r for r in reviewed if r["paper_id"] in group["paper_ids"] and set(r.get("other_database_ids",[])) & set(group["paper_ids"])),{})
        reviewed_matches = review.get("matching_author_names",0)
        identifiers = bool((dois[0] and dois[0]==dois[1]) or urls[0]&urls[1])
        identical_title = title_identity(keep["title"]) == title_identity(drop["title"])
        if not (identifiers or matching or reviewed_matches or identical_title):
            raise ValueError(f"insufficient independent evidence: {group}")
        evidence = {**group,"same_identifier":identifiers,"matching_authors":sorted(matching),"official_authors":official_authors,"reviewed_author_matches":reviewed_matches,"titles":[p["title"] for p in pair],"dois":dois,"keys":[p["dblp_key"] for p in pair]}
        merges.append({"keeper_id":keep["paper_id"],"removed_id":drop["paper_id"],"reason":group["evidence"],"evidence":evidence})
    return {"version":1,"audit_date":"2026-12-01","expected_before_count":len(papers),"corrections":list(corrections.values()),"presentations":appearances,"merges":merges}


if __name__ == "__main__":
    manifest = build(Path(sys.argv[1]))
    output=Path(sys.argv[2])
    raw=(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n").encode("utf-8")
    output.write_bytes(gzip.compress(raw,mtime=0) if output.suffix==".gz" else raw)
    print(json.dumps({"corrections":len(manifest["corrections"]),"types":dict(Counter(r["values"]["record_type"] for r in manifest["corrections"])),"presentations":len(manifest["presentations"]),"merges":len(manifest["merges"])}))
