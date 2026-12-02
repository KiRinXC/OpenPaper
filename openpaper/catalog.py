"""Paper identity, content classification, and presentation provenance.

Schema setup is separate from transactional repairs. No function in this
module downloads a paper or infers that a disappeared URL means withdrawal.
"""
from __future__ import annotations

import html
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit


TYPE_LABELS = {
    "research": "研究论文",
    "position": "Position",
    "journal_presentation": "期刊展示／再版",
    "student_abstract": "学生摘要",
    "demo": "演示论文",
    "doctoral_abstract": "博士生论坛",
    "undergraduate_abstract": "本科生论坛",
    "senior_presentation": "资深成员报告",
    "new_faculty": "新教师专题",
    "emerging_trend": "新兴趋势",
    "unclassified": "类型待核验",
    "invited_talk": "邀请报告",
    "keynote": "主题演讲",
    "award_discussion": "历史论文回顾",
    "front_matter": "前言／目录",
}
DEFAULT_TYPES = ("research", "position")
NON_PAPERS = frozenset({"invited_talk", "keynote", "award_discussion", "front_matter"})
ACADEMIC_TYPES = tuple(k for k in TYPE_LABELS if k not in NON_PAPERS)


class CatalogError(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def title_identity(value: str) -> str:
    text = html.unescape(value)
    greek = {"alpha": "α", "beta": "β", "gamma": "γ", "mu": "μ", "nabla": "∇", "psi": "ψ", "pi": "π", "partial": "∂", "infty": "∞"}
    for name, symbol in greek.items():
        text = re.sub(r"\\" + name + r"\b", symbol, text)
    text = re.sub(r"\\(?:textsc|textbf|textit|textrm|mathrm|mathbf|mathcal|mathbb|underline|operatorname)\s*", "", text)
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum() or c in "∇∂∞")


def person_identity(value: str) -> str:
    value = re.sub(r"\s+\d{4}$", "", value)
    text = unicodedata.normalize("NFKD", value).casefold()
    return " ".join(re.findall(r"[^\W\d_]+", "".join(c for c in text if not unicodedata.combining(c))))


def strong_url_identity(value: str | None) -> str | None:
    if not value:
        return None
    url = urlsplit(value)
    host = (url.hostname or "").lower().removeprefix("www.")
    path = url.path.rstrip("/")
    if host == "openreview.net" and path in {"/forum", "/pdf"}:
        identifier = parse_qs(url.query).get("id", [""])[0]
        return "openreview:" + identifier if identifier else None
    if host in {"proceedings.iclr.cc", "proceedings.neurips.cc", "papers.nips.cc", "datasets-benchmarks-proceedings.neurips.cc"}:
        match = re.search(r"/(20\d{2})/hash/([a-fA-F0-9]+)-", path)
        if match:
            return ("iclr:" if "iclr" in host else "neurips:") + match[1] + ":" + match[2].lower()
    if host == "ojs.aaai.org" and re.search(r"/article/view/\d+$", path):
        return "aaai:" + path.rsplit("/", 1)[-1]
    if host == "usenix.org" and "/presentation/" in path:
        return host + path
    if host == "proceedings.mlr.press" and re.fullmatch(r"/v\d+/[^/]+\.html", path):
        return host + path
    if host in {"doi.org", "dx.doi.org"} and path.startswith("/10."):
        return "doi:" + path[1:].casefold()
    return None


def infer_type(title: str, track: str | None = None) -> str:
    combined = f"{track or ''} {title}".casefold()
    if "student abstract" in combined:
        return "student_abstract"
    if "doctoral consortium" in combined or "doctoral symposium" in combined:
        return "doctoral_abstract"
    if "undergraduate consortium" in combined:
        return "undergraduate_abstract"
    if "abstract reprint" in combined or "journal track" in combined or "journal presentation" in combined:
        return "journal_presentation"
    if re.match(r"\s*position\s*:", title, re.I) or "position paper" in (track or "").casefold() or re.search(r"/icml20\d{2}p$", track or ""):
        return "position"
    for phrase, kind in (("senior member", "senior_presentation"), ("new faculty", "new_faculty"), ("emerging trends", "emerging_trend"), ("demonstration track", "demo")):
        if phrase in combined:
            return kind
    if re.search(r"\((?:demonstration|demo)\)", title, re.I):
        return "demo"
    if re.match(r"\s*keynote\s*:", title, re.I) or re.search(r"\(keynote(?: address)?\)\.?$", title, re.I):
        return "keynote"
    if title.strip().lower().rstrip(".") in {"preface", "table of contents"}:
        return "front_matter"
    return "research"


def table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def ensure_catalog_schema(connection: sqlite3.Connection) -> None:
    columns = {r[1] for r in connection.execute("PRAGMA table_info(papers)")}
    added = "record_type" not in columns
    for name, declaration in {
        "record_type": "TEXT NOT NULL DEFAULT 'research'",
        "bibliographic_year": "INTEGER",
        "publication_venue": "TEXT",
    }.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE papers ADD COLUMN {name} {declaration}")
    statements = [
        "CREATE TABLE IF NOT EXISTS ingestion_exclusions (source TEXT NOT NULL, external_id TEXT NOT NULL, reason TEXT NOT NULL, source_url TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(source, external_id))",
        "CREATE INDEX IF NOT EXISTS idx_papers_normalized_doi ON papers (LOWER(doi))",
        "CREATE INDEX IF NOT EXISTS idx_papers_catalog_type ON papers (record_type, year, venue)",
        "CREATE TABLE IF NOT EXISTS paper_id_aliases (alias TEXT PRIMARY KEY, paper_id TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS idx_paper_alias_target ON paper_id_aliases (paper_id)",
        "CREATE TABLE IF NOT EXISTS paper_classifications (paper_id TEXT PRIMARY KEY, values_json TEXT NOT NULL, priority INTEGER NOT NULL, source_url TEXT, evidence_json TEXT, updated_at TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS paper_presentations (paper_id TEXT NOT NULL, venue TEXT NOT NULL, event_year INTEGER NOT NULL, record_type TEXT NOT NULL, source TEXT NOT NULL, external_id TEXT NOT NULL, source_url TEXT, title TEXT, last_seen_at TEXT NOT NULL, PRIMARY KEY(source, external_id))",
        "CREATE INDEX IF NOT EXISTS idx_paper_presentations_lookup ON paper_presentations (paper_id, event_year, venue)",
        "CREATE TABLE IF NOT EXISTS paper_merge_history (removed_id TEXT PRIMARY KEY, keeper_id TEXT NOT NULL, reason TEXT NOT NULL, evidence_json TEXT NOT NULL, removed_record_json TEXT NOT NULL, children_json TEXT NOT NULL, merged_at TEXT NOT NULL)",
    ]
    for statement in statements:
        connection.execute(statement)
    if added:
        # This is an initial migration, never part of ordinary polling/reads.
        old_factory = connection.row_factory
        connection.row_factory = sqlite3.Row
        try:
            updates = []
            for row in connection.execute("SELECT * FROM papers"):
                p = dict(row)
                kind = infer_type(p["title"], p.get("track"))
                scope = int(p.get("is_in_scope", 1))
                reason = p.get("scope_reason", "main_proceedings")
                if kind not in DEFAULT_TYPES:
                    scope, reason = 0, kind
                elif kind == "position" and (scope or re.search(r"/icml20\d{2}p$", p.get("toc_url") or "")):
                    scope, reason = 1, kind
                bib_year = p.get("publication_year") if p.get("dblp_record_key") and kind != "journal_presentation" else None
                updates.append((kind, bib_year, scope, reason, p["dblp_key"]))
            if "is_in_scope" in columns:
                connection.executemany("UPDATE papers SET record_type=?, bibliographic_year=?, is_in_scope=?, scope_reason=? WHERE dblp_key=?", updates)
            else:
                connection.executemany("UPDATE papers SET record_type=?, bibliographic_year=? WHERE dblp_key=?", [(a,b,e) for a,b,c,d,e in updates])
            document = 'document_url' if 'document_url' in columns else 'NULL'
            connection.execute(f"INSERT OR IGNORE INTO paper_presentations SELECT paper_id,venue,year,record_type,'legacy',paper_id,{document},title,COALESCE(updated_at,?) FROM papers WHERE paper_id IS NOT NULL", (now(),))
        finally:
            connection.row_factory = old_factory


def resolve_paper_id(connection: sqlite3.Connection, identifier: str) -> str | None:
    row = connection.execute("SELECT paper_id FROM papers WHERE paper_id=? OR dblp_key=?", (identifier, identifier)).fetchone()
    if row:
        return str(row[0])
    if table_exists(connection, "paper_id_aliases"):
        row = connection.execute("SELECT paper_id FROM paper_id_aliases WHERE alias=?", (identifier,)).fetchone()
        if row:
            return str(row[0])
    return None


def add_alias(connection: sqlite3.Connection, alias: str, paper_id: str, reason: str) -> None:
    existing = connection.execute("SELECT paper_id FROM paper_id_aliases WHERE alias=?", (alias,)).fetchone()
    if existing and existing[0] != paper_id:
        raise CatalogError(f"alias already belongs to another paper: {alias}")
    connection.execute("INSERT OR IGNORE INTO paper_id_aliases VALUES (?,?,?,?)", (alias, paper_id, reason, now()))


def annotation_values(connection: sqlite3.Connection, paper_id: str) -> dict:
    row = connection.execute("SELECT values_json FROM paper_classifications WHERE paper_id=?", (paper_id,)).fetchone()
    return json.loads(row[0]) if row else {}


def classified_record(connection: sqlite3.Connection, record: dict) -> dict:
    result = dict(record)
    kind = record.get("record_type") or infer_type(str(record["title"]), record.get("track") or record.get("toc_url"))
    if kind == "research" and not record.get("record_type"):
        previous = connection.execute("SELECT record_type FROM papers WHERE paper_id=?", (record["paper_id"],)).fetchone()
        if previous and previous[0] not in {"research", "unclassified"}:
            # DBLP often omits the previously verified proceedings track.
            kind = previous[0]
    if kind not in TYPE_LABELS:
        raise CatalogError(f"unknown record type: {kind}")
    result["record_type"] = kind
    result["publication_venue"] = record.get("publication_venue")
    result["bibliographic_year"] = record.get("publication_year") if record.get("dblp_record_key") and kind != "journal_presentation" else None
    if kind not in DEFAULT_TYPES:
        result.update(is_in_scope=0, scope_reason=kind)
    elif kind == "position" and (record.get("is_in_scope", 1) or re.search(r"/icml20\d{2}p$", record.get("toc_url") or "")):
        result.update(is_in_scope=1, scope_reason=kind)
    result.update(annotation_values(connection, str(record["paper_id"])))
    return result


def set_classification(connection: sqlite3.Connection, paper_id: str, values: dict, *, source_url: str | None, priority: int = 80, evidence: dict | None = None) -> None:
    values = dict(values)
    allowed = {"record_type", "venue", "venue_name", "year", "bibliographic_year", "publication_venue", "is_in_scope", "scope_reason"}
    if not values or set(values) - allowed:
        raise CatalogError("invalid classification fields")
    kind = values.get("record_type")
    if kind is not None and kind not in TYPE_LABELS:
        raise CatalogError(f"unknown record type: {kind}")
    if kind in NON_PAPERS:
        values.update(is_in_scope=0, scope_reason=kind)
    prior = connection.execute("SELECT values_json, priority FROM paper_classifications WHERE paper_id=?", (paper_id,)).fetchone()
    if prior and prior[1] > priority:
        values = json.loads(prior[0])
    else:
        # A low-confidence generic observation cannot erase a known type.
        if prior and priority <= 10 and kind == "research":
            values = json.loads(prior[0])
        else:
            values = {**(json.loads(prior[0]) if prior else {}), **values}
            connection.execute("INSERT INTO paper_classifications VALUES (?,?,?,?,?,?) ON CONFLICT(paper_id) DO UPDATE SET values_json=excluded.values_json,priority=excluded.priority,source_url=excluded.source_url,evidence_json=excluded.evidence_json,updated_at=excluded.updated_at", (paper_id,json.dumps(values,ensure_ascii=False),priority,source_url,json.dumps(evidence or {},ensure_ascii=False),now()))
    if values.get("record_type") in NON_PAPERS:
        values.update(is_in_scope=0, scope_reason=values["record_type"])
    connection.execute("UPDATE papers SET " + ",".join(f"{key}=?" for key in values) + " WHERE paper_id=?", (*values.values(),paper_id))
    # Initial observations must not retain the misattributed conference/type.
    if "venue" in values:
        connection.execute("UPDATE paper_presentations SET venue=? WHERE paper_id=?", (values["venue"],paper_id))
    if kind:
        connection.execute("UPDATE paper_presentations SET record_type=? WHERE paper_id=? AND source='legacy'", (values["record_type"],paper_id))


def register_presentation(connection: sqlite3.Connection, *, paper_id: str, venue: str, event_year: int, record_type: str, source: str, external_id: str, source_url: str | None, title: str) -> None:
    correction = annotation_values(connection, paper_id)
    venue = correction.get("venue", venue)
    if correction.get("record_type") in NON_PAPERS:
        record_type = correction["record_type"]
    connection.execute("INSERT INTO paper_presentations VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(source,external_id) DO UPDATE SET paper_id=excluded.paper_id,venue=excluded.venue,event_year=excluded.event_year,record_type=excluded.record_type,source_url=COALESCE(excluded.source_url,source_url),title=excluded.title,last_seen_at=excluded.last_seen_at", (paper_id,venue,event_year,record_type,source,external_id,source_url,title,now()))


def register_strong_url(connection: sqlite3.Connection, paper_id: str, url: str | None) -> None:
    identity = strong_url_identity(url)
    if not identity:
        return
    row = connection.execute("SELECT paper_id FROM paper_external_ids WHERE source='canonical_url' AND external_id=?", (identity,)).fetchone()
    if row and row[0] != paper_id:
        # Collision is evidence for review, never a silent identity reassignment.
        return
    stamp = now()
    connection.execute("INSERT INTO paper_external_ids VALUES (?,'canonical_url',?,?,?,?) ON CONFLICT(source,external_id) DO UPDATE SET last_seen_at=excluded.last_seen_at", (paper_id,identity,url,stamp,stamp))


def _rows(connection: sqlite3.Connection, table: str, column: str, value: str) -> list[dict]:
    if not table_exists(connection,table):
        return []
    cursor = connection.execute(f"SELECT * FROM {table} WHERE {column}=?", (value,))
    names = [d[0] for d in cursor.description]
    return [dict(zip(names,r)) for r in cursor.fetchall()]


def _insert_ignore(connection: sqlite3.Connection, table: str, row: dict) -> None:
    columns = list(row)
    connection.execute(f"INSERT OR IGNORE INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", tuple(row[c] for c in columns))


def merge_papers(connection: sqlite3.Connection, keeper_id: str, removed_id: str, *, reason: str, evidence: dict) -> dict:
    """Merge an explicitly reviewed pair inside the caller's transaction."""
    if not connection.in_transaction:
        raise CatalogError("paper merge requires an explicit transaction")
    keeper_id = resolve_paper_id(connection,keeper_id) or keeper_id
    actual_removed = resolve_paper_id(connection,removed_id)
    if actual_removed == keeper_id:
        return {"status":"already_merged","keeper_id":keeper_id,"removed_id":removed_id}
    keep_rows = _rows(connection,"papers","paper_id",keeper_id)
    drop_rows = _rows(connection,"papers","paper_id",removed_id)
    if len(keep_rows)!=1 or len(drop_rows)!=1:
        raise CatalogError("merge references a missing canonical paper")
    keep,drop=keep_rows[0],drop_rows[0]
    kd,dd=(str(p.get('doi') or '').casefold() for p in (keep,drop))
    if kd and dd and kd!=dd and not kd.startswith('10.48550/') and not dd.startswith('10.48550/'):
        raise CatalogError("refusing to merge conflicting publisher DOIs")
    key,old_key=keep['dblp_key'],drop['dblp_key']
    children={t:_rows(connection,t,'dblp_key',old_key) for t in ('paper_authors','paper_author_affiliations','abstract_attempts','affiliation_attempts','manual_abstract_reviews')}
    children.update({t:_rows(connection,t,'paper_id',removed_id) for t in ('favorites','paper_external_ids','paper_classifications','paper_presentations')})
    connection.execute("INSERT INTO paper_merge_history VALUES (?,?,?,?,?,?,?)", (removed_id,keeper_id,reason,json.dumps(evidence,ensure_ascii=False),json.dumps(drop,ensure_ascii=False),json.dumps(children,ensure_ascii=False),now()))
    changes={}
    for field in ('doi','doi_source','pdf_url','document_url','authors_json','author_names'):
        if not keep.get(field) and drop.get(field):
            changes[field]=drop[field]
    if not keep.get('abstract') and drop.get('abstract'):
        for field in ('abstract','abstract_status','abstract_source','abstract_source_url','source_paper_id','match_method','match_confidence','abstract_fetched_at','last_error'):
            if field in keep:changes[field]=drop.get(field)
        changes['abstract_status']='found'
    if changes:
        connection.execute("UPDATE papers SET "+','.join(f'{f}=?' for f in changes)+" WHERE paper_id=?", (*changes.values(),keeper_id))
    target_authors=_rows(connection,'paper_authors','dblp_key',key)
    if not target_authors:
        for row in children['paper_authors']:
            _insert_ignore(connection,'paper_authors',{**row,'dblp_key':key})
        target_authors=_rows(connection,'paper_authors','dblp_key',key)
    author_positions={}
    for old_author in children['paper_authors']:
        found=[a['position'] for a in target_authors if person_identity(a['name'])==person_identity(old_author['name']) or (a.get('dblp_pid') and a.get('dblp_pid')==old_author.get('dblp_pid'))]
        if len(found)==1:author_positions[old_author['position']]=found[0]
    for row in children['paper_author_affiliations']:
        position=author_positions.get(row['author_position'])
        if position is None:continue  # preserved in the archive; never attach to a wrong author
        exists=connection.execute("SELECT 1 FROM paper_author_affiliations WHERE dblp_key=? AND author_position=? AND display_name=? AND source=?", (key,position,row['display_name'],row['source'])).fetchone()
        if exists:continue
        ordinal=connection.execute("SELECT COALESCE(MAX(affiliation_position),0)+1 FROM paper_author_affiliations WHERE dblp_key=? AND author_position=?", (key,position)).fetchone()[0]
        _insert_ignore(connection,'paper_author_affiliations',{**row,'dblp_key':key,'author_position':position,'affiliation_position':ordinal})
    for table in ('abstract_attempts','affiliation_attempts','manual_abstract_reviews'):
        for row in children[table]:_insert_ignore(connection,table,{**row,'dblp_key':key})
    for row in children['favorites']:
        _insert_ignore(connection,'favorites',{**row,'paper_id':keeper_id})
    for table in ('paper_external_ids','paper_presentations'):
        connection.execute(f"UPDATE {table} SET paper_id=? WHERE paper_id=?", (keeper_id,removed_id))
    connection.execute("UPDATE paper_id_aliases SET paper_id=? WHERE paper_id=?", (keeper_id,removed_id))
    add_alias(connection,removed_id,keeper_id,reason)
    add_alias(connection,old_key,keeper_id,reason)
    # A canonical published record controls bibliographic year and conference.
    # The donor's distinct presentation context has already been retained above.
    if not _rows(connection,'paper_classifications','paper_id',keeper_id) and children['paper_classifications']:
        donor=dict(children['paper_classifications'][0]);values=json.loads(donor['values_json'])
        values={k:v for k,v in values.items() if k not in {'year','bibliographic_year','venue','venue_name'}}
        if keep.get('dblp_record_key') and values.get('record_type')=='journal_presentation':values={}
        if values:set_classification(connection,keeper_id,values,source_url=donor['source_url'],priority=donor['priority'])
    for table in ('paper_author_affiliations','paper_authors','abstract_attempts','affiliation_attempts','manual_abstract_reviews'):
        if table_exists(connection,table):connection.execute(f"DELETE FROM {table} WHERE dblp_key=?", (old_key,))
    for table in ('favorites','paper_classifications'):
        if table_exists(connection,table):connection.execute(f"DELETE FROM {table} WHERE paper_id=?", (removed_id,))
    connection.execute("DELETE FROM papers WHERE paper_id=?", (removed_id,))
    return {"status":"merged","keeper_id":keeper_id,"removed_id":removed_id,"abstract_recovered":bool(changes.get('abstract'))}
