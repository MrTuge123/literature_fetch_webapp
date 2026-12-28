"""Read-only transport for the history export. The browser assembles all pages
before grouping by date or resolving aliases (web/src/historyExport.ts)."""
import hashlib
from datetime import date, datetime, timedelta, timezone
from itertools import zip_longest
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.settings import RankingChoice
from digest import paper

DAYS = {"week": 7, "month": 30, "three_months": 90, "all": None}

# Fixed JSONL schema. Do not expose arbitrary storage fields or future additions.
RANKED_FIELDS = (
    "title", "score", "relevance", "relevance_for", "rank", "posted_at", "first_seen", "last_seen",
    "journal", "year", "journal_citedness", "preprint", "review_tagged", "databanks", "top_author",
    "key_authors", "keyword_hits", "keywords", "summary", "abstract", "link", "pmid", "doi", "arxiv_id",
    "openalex_id", "references", "sources", "ids",
)


class Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    after: str = Field(pattern=r"^HIST#.+$")
    as_of: date = Field(ge=date(2, 1, 1))
    scope: str

    @field_validator("after")
    @classmethod
    def valid_key(cls, value):
        if len(value.encode()) > 1024:
            raise ValueError("invalid history key")
        return value


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    range: Literal["week", "month", "three_months", "all"]
    view: Literal["delivered", "ranked"] = "delivered"
    cursor: Cursor | None = None


def _ranked_row(record):
    def author(a):
        return {key: a.get(key) for key in ("id", "name", "h", "role")}

    row = {key: record.get(key) for key in RANKED_FIELDS}
    row["top_author"] = author(record["top_author"]) if record.get("top_author") else None
    row["key_authors"] = [author(a) for a in record.get("key_authors") or []]
    return row


def _profile(prefs):
    if prefs is None:
        return None
    # Migrated settings can exceed the website form's limits. Project directly
    # from Preferences and never include outputs, login details or provider config.
    profile = prefs.model_dump(include={"name", "topic", "query", "interest", "journals",
                                        "max_papers", "days_back"})
    profile["sources"] = {k: v.model_dump(include={"enabled", "query"})
                          for k, v in prefs.sources.items() if v is not None}
    profile["ranking"] = prefs.ranking.model_dump(include=set(RankingChoice.model_fields))
    return profile


def _row(key, record):
    doi = paper.norm_doi(record.get("doi"))
    pmid = str(record.get("pmid") or "").strip() or None
    arxiv = paper.norm_arxiv(record.get("arxiv_id"))
    oa = (record.get("openalex_id") or "").strip().rstrip("/").split("/")[-1].upper() or None
    title = record.get("title") or None
    identifiers = {"doi": doi, "pmid": pmid, "arxiv_id": arxiv, "openalex_id": oa}
    # Keep historical aliases (including IDs from merged preprints). Only long
    # normalized titles participate in matching, as in the digest pipeline.
    aliases = set(record.get("ids") or []) | paper.ids({**identifiers, "title": title})
    if oa:
        aliases.add("openalex:" + oa)
    if not aliases:
        aliases.add("record:" + hashlib.sha256(key.encode()).hexdigest())

    key_authors = record.get("key_authors") or []
    if not key_authors and record.get("top_author"):
        key_authors = [record["top_author"]]
    # A missing display name must not drop a known author or shift the remaining
    # IDs onto the original source's (potentially differently ordered) byline.
    names = record.get("author_names") or []
    key_names = {a["id"]: a.get("name") for a in key_authors if a.get("id")}
    researchers = [{"id": aid, "name": name or key_names.get(aid)}
                   for aid, name in zip_longest(record.get("author_ids") or [], names) if aid]
    if not researchers:
        researchers = [{"id": a.get("id"), "name": a.get("name")} for a in key_authors]
    byline = record.get("authors") or record.get("author_names")
    authors = byline or [a["name"] for a in researchers if a["name"]]
    link = record.get("link") or paper.url(identifiers) or None
    return {
        "date": record["posted_at"], "rank": record.get("rank"),
        "summary": record.get("summary") or None, "relevance": record.get("relevance"),
        "publication": {
            **identifiers, "aliases": sorted(aliases), "title": title,
            "journal": record.get("journal") or None, "year": record.get("year"),
            "publication_date": record.get("publication_date") or None,
            "link": link, "sources": record.get("sources") or [],
            "authors": authors, "author_coverage": "byline" if byline else "key" if authors else "unknown",
            "researchers": researchers, "references": record.get("references") or None,
            # None = saved before these were kept; databanks None also = not found through PubMed.
            "review_tagged": record.get("review_tagged"), "databanks": record.get("databanks"),
        },
    }


class InvalidCursor(ValueError):
    pass


def read_page(store, sid, request: ExportRequest):
    cursor = request.cursor
    today = datetime.now(timezone.utc).date()
    end = cursor.as_of if cursor else today
    # Catch accidental continuation after a sign-in or range change. This is
    # not authorization: every Query is scoped independently to the JWT sub.
    ranked = request.view == "ranked"
    scope = hashlib.sha256(f"{sid}:{request.range}:{end}:{request.view}".encode()).hexdigest()
    if cursor and (cursor.scope != scope or end > today):
        raise InvalidCursor("restart the history export with a new cursor")
    days = DAYS[request.range]
    start = (end - timedelta(days=days - 1)).isoformat() if days else None
    records, after = store.history_page(sid, start, end.isoformat(), cursor.after if cursor else None,
                                        ranked=ranked)
    page = {
        "schema_version": 1, "export_date": end.isoformat(),
        "range": {"preset": request.range, "start": start, "end": end.isoformat()},
        "next_cursor": {"after": after, "as_of": end.isoformat(), "scope": scope} if after else None,
    }
    if ranked:
        return {**page, "view": "ranked", "records": [_ranked_row(record) for _, record in records]}
    return {
        **page,
        "profile": _profile(store.load_preferences(sid)) if not cursor else None,
        "records": [_row(key, record) for key, record in records],
    }
