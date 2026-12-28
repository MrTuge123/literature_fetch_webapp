"""Every candidate paper a subscriber's runs have ranked, kept for trend summaries:
history/<subscriber>.jsonl, one paper per line (JSON Lines).

- save_history(sid, ranked, posted):  add this run's ranked candidates. A paper that is already
      in the file (any shared PMID, DOI, arXiv ID or title, the same rule as seen/) updates its
      line instead of adding another: the newest run's score, rank and details win, first_seen and
      posted_at keep the earliest date, an empty value never replaces a filled one, and a review
      label or data link found in any run is kept.
- load_history(sid):  the records, one per paper, in the order they were first seen.

Also merges one history file into another (the GitHub workflow uses this):
    python -m digest.history merge FROM.jsonl INTO.jsonl
"""
import json
import os
import sys
from datetime import datetime, timezone

from digest import paper
from digest.store import atomic_write

HISTORY_DIR = "history"


def history_path(sid):
    return os.path.join(HISTORY_DIR, f"{sid}.jsonl")


def record(p, rank, today, posted):
    """What to keep of one ranked paper: a snapshot from this run."""
    snapshot = {
        "title": p["title"],
        "score": p["score"],
        "relevance": p.get("relevance"),               # Kimi's 0-10 fit to the interest; None = not scored
        "relevance_for": p.get("relevance_for"),       # how it was judged (relevance.stamp); reused if unchanged
        "rank": rank,                                   # 1 = best candidate of that run
        "posted_at": today if posted else None,         # None = never posted
        "first_seen": today,
        "last_seen": today,
        "journal": p["journal"],
        "year": p.get("year"),                          # publication year (OpenAlex); None = unknown
        "journal_citedness": (p.get("source") or {}).get("citedness"),   # ~ impact factor; None = unknown
        "preprint": p["preprint"],
        "review_tagged": bool(p.get("review_tagged")),  # a source labels it a review (paper.REVIEW_TYPES)
        "databanks": p.get("databanks"),                # PubMed's data links (paper.merge_databanks)
        "top_author": p.get("top_author"),              # {id, name, h, role}
        "key_authors": p.get("key_authors", []),        # co-first + corresponding authors, with h-index
        "keyword_hits": p.get("keyword_hits", []),
        "keywords": p["keywords"],
        "summary": p.get("summary"),                    # Kimi's summary (posted papers only)
        "abstract": p["abstract"],
        "link": paper.url(p),
        "pmid": p["pmid"],
        "doi": p["doi"],
        "arxiv_id": p["arxiv_id"],
        "openalex_id": p.get("openalex_id"),
        "references": p.get("references"),              # OpenAlex IDs of the works it cites ([] = not known yet)
        "sources": p["sources"],
        "ids": sorted(paper.ids(p)),                    # what duplicates are matched on
    }
    if posted:
        # OpenAlex names and IDs align with each other, not necessarily with the source byline.
        for field in ("authors", "author_names", "author_ids", "publication_date"):
            if p.get(field):
                snapshot[field] = p[field]
    return snapshot


def _merge(a, b):
    """One record from two records of the same paper."""
    old, new = (b, a) if b["last_seen"] < a["last_seen"] else (a, b)
    out = {**old, **{k: v for k, v in new.items() if v not in (None, "", [])}}
    out["ids"] = sorted(set(a["ids"]) | set(b["ids"]))
    out["first_seen"] = min(a["first_seen"], b["first_seen"])
    posted = [d for d in (a["posted_at"], b["posted_at"]) if d]
    out["posted_at"] = min(posted) if posted else None
    # A review label or data link found in either run is kept. Records saved before these
    # fields existed have neither, which means unknown: don't turn that into False or [].
    tags = [r["review_tagged"] for r in (a, b) if r.get("review_tagged") is not None]
    if tags:
        out["review_tagged"] = any(tags)
    databanks = paper.merge_databanks(a.get("databanks"), b.get("databanks"))
    if databanks is not None:
        out["databanks"] = databanks
    return out


def _combine(records):
    """Merge records that share any ID into one, keeping the order papers were first added."""
    out, index = [], {}                                 # index: ID -> position in out
    for r in records:
        hits = sorted({index[i] for i in r["ids"] if i in index})
        if not hits:
            index.update({i: len(out) for i in r["ids"]})
            out.append(r)
            continue
        keep = hits[0]
        for h in hits[1:]:                              # r links papers that were separate until now
            out[keep], out[h] = _merge(out[keep], out[h]), None
        out[keep] = _merge(out[keep], r)
        index.update({i: keep for i in out[keep]["ids"]})
    return [r for r in out if r is not None]


def read_history(path):
    """The records in a history file, one per paper (lines of the same paper, e.g. after a
    git merge kept both versions, are combined)."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return _combine(json.loads(line) for line in f if line.strip())


def _write(path, records):
    lines = (json.dumps(r, ensure_ascii=False) + "\n" for r in _combine(records))
    atomic_write(path, "".join(lines), prefix=".history-")


def load_history(sid):
    return read_history(history_path(sid))


def save_history(sid, ranked, posted):
    """Add this run's candidates (best first, as ranked) to the subscriber's history.
    `posted` are the ones at least one chat received."""
    path = history_path(sid)
    _write(path, read_history(path) + new_records(ranked, posted))


def new_records(ranked, posted, today=None):
    """This run's ranked candidates (best first) as history records; `posted` = ones a chat received."""
    today = today or datetime.now(timezone.utc).date().isoformat()
    return [record(p, rank, today, p in posted) for rank, p in enumerate(ranked, 1)]


def combine(records):
    """Records sharing any ID merged into one per paper (the rule every store uses)."""
    return _combine(records)


def apply_references(records, updates):
    """Fill in OpenAlex IDs and reference lists looked up later (digest/connections.py):
    updates is {OpenAlex ID or DOI: {"openalex_id", "references"}}. Changes records in place."""
    for r in records:
        u = updates.get(r.get("openalex_id")) or updates.get(r.get("doi"))
        if u:
            r["openalex_id"] = r.get("openalex_id") or u["openalex_id"]
            if u["references"]:
                r["references"] = u["references"]
    return records


def apply_years(records, years):
    """Fill in publication years looked up later (scripts/backfill_years.py): years is
    {OpenAlex ID or DOI: year}. Never replaces a year already there. Changes records in place."""
    for r in records:
        y = years.get(r.get("openalex_id")) or years.get(r.get("doi"))
        if y and not r.get("year"):
            r["year"] = y
    return records


def set_references(sid, updates):
    """Save OpenAlex IDs and reference lists looked up after a paper was first saved."""
    if not updates:
        return
    path = history_path(sid)
    _write(path, apply_references(read_history(path), updates))


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "merge":
        sys.exit("Usage: python -m digest.history merge FROM.jsonl INTO.jsonl")
    _write(sys.argv[3], read_history(sys.argv[3]) + read_history(sys.argv[2]))
