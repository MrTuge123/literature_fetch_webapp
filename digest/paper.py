"""One paper, whichever source found it, and merging the same paper found by several sources.

A paper is a dict made by new(). Its IDs (PMID, DOI, arXiv ID, normalized title) decide
whether two records are the same paper, and are what seen/<subscriber>.json remembers.
"""
import html
import re
from urllib.parse import quote

ARXIV_DOI_PREFIX = "10.48550/arxiv."          # DataCite DOIs arXiv gives every preprint
MIN_TITLE_KEY = 30                            # shorter titles are too generic to match papers on
REVIEW_TYPES = {"review", "systematicreview", "scopingreview", "metaanalysis", "networkmetaanalysis"}
DATA_URLS = (                                 # data links by the ID's shape (see data_links)
    (r"10\.\d{4,9}/\S+", "https://doi.org/{}"),                           # figshare, Dryad, PDB...
    (r"NCT\d{8}", "https://clinicaltrials.gov/study/{}"),
    (r"G(SE|SM|PL|DS)\d+", "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={}"),
    (r"PRJ[A-Z]{2}\d+", "https://www.ncbi.nlm.nih.gov/bioproject/{}"),
    (r"phs\d{6}(\.v\d+\.p\d+)?", "https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id={}"),
    (r"[SED]R[APRSX]\d+", "https://www.ncbi.nlm.nih.gov/sra/{}"),
)


def has_review_type(types):
    """Match whole API labels only. MetaAnalysis and Meta-Analysis mean the same thing.
    A missing label leaves the paper untagged, as do peer reviews and book reviews."""
    if isinstance(types, str):
        types = types.split(";")
    return any(re.sub(r"[\s_-]+", "", label.casefold()) in REVIEW_TYPES
               for label in types or () if isinstance(label, str))


def merge_databanks(a, b):
    """Data links from two records of one paper, as [{"bank": "GEO", "ids": ["GSE1"]}].
    Only PubMed lists them: None = no PubMed record was read, [] = PubMed lists none."""
    if a is None and b is None:
        return None
    banks = {}
    for d in (a or []) + (b or []):
        ids = banks.setdefault(d["bank"], [])
        ids += [i for i in d["ids"] if i not in ids]
    return [{"bank": bank, "ids": ids} for bank, ids in banks.items()]


def norm_doi(doi):
    """'https://doi.org/10.1/ABC' -> '10.1/abc'"""
    if not doi:
        return None
    d = doi.strip().lower()
    d = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", d)
    return d or None


def norm_arxiv(aid):
    """'http://arxiv.org/abs/2409.01234v2', 'arXiv:2409.01234' -> '2409.01234'"""
    if not aid:
        return None
    a = re.sub(r"^(https?://(export\.)?arxiv\.org/(abs|pdf)/|arxiv:)", "", aid.strip(), flags=re.I)
    return re.sub(r"v\d+$", "", a) or None


def clean_text(s):
    """Drop HTML/XML tags and entities, collapse whitespace."""
    if not s:
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def norm_title(title):
    return " ".join(re.findall(r"[a-z0-9]+", (title or "").lower()))


def new(source, title, abstract="", authors=(), journal="", doi=None, pmid=None, arxiv_id=None,
        openalex_id=None, url=None, keywords=(), co_first=(), preprint=False, publication_types=(),
        databanks=None):
    """A paper record. `source` is the display name of the source that found it."""
    arxiv_id = norm_arxiv(arxiv_id)
    doi = norm_doi(doi)
    if not doi and arxiv_id:
        doi = ARXIV_DOI_PREFIX + arxiv_id     # lets OpenAlex find the preprint by DOI
    return {
        "sources": [source],
        "title": clean_text(title) or "(no title)",
        "abstract": clean_text(abstract),
        "authors": [a for a in authors if a],
        "journal": journal or "",
        "doi": doi,
        "pmid": str(pmid) if pmid else None,
        "arxiv_id": arxiv_id,
        "openalex_id": openalex_id,
        "link": url,
        "keywords": [k for k in keywords if k],
        "co_first": list(co_first),           # [(position, last name)], PubMed only
        "preprint": bool(preprint),
        "review_tagged": has_review_type(publication_types),
        "databanks": merge_databanks(databanks, None),   # PubMed only, see merge_databanks
    }


def ids(p):
    """Every ID the paper is known by (also what seen files store)."""
    out = set()
    if p.get("pmid"):
        out.add(p["pmid"])
    if p.get("doi"):
        out.add(p["doi"])
    if p.get("arxiv_id"):
        out.add("arxiv:" + p["arxiv_id"])
    t = norm_title(p.get("title"))
    if len(t) >= MIN_TITLE_KEY:
        out.add("title:" + t)
    return out


def key(p):
    """One stable ID for the paper (for caches)."""
    for k in ("doi", "pmid"):
        if p.get(k):
            return p[k]
    if p.get("arxiv_id"):
        return "arxiv:" + p["arxiv_id"]
    return "title:" + norm_title(p["title"])


def url(p):
    """Best link: PubMed page, else the publisher DOI, else arXiv, else whatever the source gave."""
    if p.get("pmid"):
        return f"https://pubmed.ncbi.nlm.nih.gov/{p['pmid']}/"
    if p.get("doi") and not p["doi"].startswith(ARXIV_DOI_PREFIX):
        return f"https://doi.org/{p['doi']}"
    if p.get("arxiv_id"):
        return f"https://arxiv.org/abs/{p['arxiv_id']}"
    return p.get("link") or (f"https://doi.org/{p['doi']}" if p.get("doi") else "")


def links(p):
    """[(label, url)] for every place to read the paper, best first."""
    out = []
    if p.get("pmid"):
        out.append(("PubMed", f"https://pubmed.ncbi.nlm.nih.gov/{p['pmid']}/"))
    if p.get("doi") and not p["doi"].startswith(ARXIV_DOI_PREFIX):
        out.append(("Publisher", f"https://doi.org/{p['doi']}"))
    if p.get("arxiv_id"):
        out.append(("arXiv", f"https://arxiv.org/abs/{p['arxiv_id']}"))
    if not out and url(p):
        out.append(("Link", url(p)))
    return out


def data_links(p, most=3):
    """[(text, url)] for the data PubMed lists with the paper (p["databanks"]), at most `most` per
    databank. An ID is linked by its shape, because PubMed's bank names aren't always right (a GEO
    series under RefSeq, PDB entries as DOIs). Other IDs link to the paper's PubMed page, which
    lists them all."""
    page, out = url(p), []
    for d in p.get("databanks") or []:
        if not d["ids"]:
            out.append((d["bank"], page))
        for i in d["ids"][:most]:
            link = next((t.format(quote(i, safe="/:;()._-")) for shape, t in DATA_URLS
                         if re.fullmatch(shape, i)), page)
            out.append((f"{d['bank']} {i if len(i) <= 40 else i[:39] + '…'}", link))
        if len(d["ids"]) > most:
            out.append((f"{d['bank']} +{len(d['ids']) - most} more", page))
    return out


def _absorb(a, b):
    """Fill gaps in a with b's details. A published version (b) replaces a preprint (a)."""
    a["sources"] += [s for s in b["sources"] if s not in a["sources"]]
    if b.get("review_tagged"):
        a["review_tagged"] = True
    a["databanks"] = merge_databanks(a.get("databanks"), b.get("databanks"))
    if a["preprint"] and not b["preprint"]:
        a["preprint"] = False
        a["journal"] = b["journal"] or a["journal"]
        if b["doi"]:
            a["doi"] = b["doi"]
        a.pop("oa_work", None)                # OpenAlex record was for the preprint
    for f in ("doi", "pmid", "arxiv_id", "openalex_id", "link", "abstract", "journal"):
        if not a.get(f) and b.get(f):
            a[f] = b[f]
    for f in ("authors", "co_first"):
        if not a[f]:
            a[f] = b[f]
    if "oa_work" not in a and "oa_work" in b and a["preprint"] == b["preprint"]:
        a["oa_work"] = b["oa_work"]
    have = {k.lower() for k in a["keywords"]}
    a["keywords"] += [k for k in b["keywords"] if k.lower() not in have]


def merge(papers):
    """Merge records of the same paper (shared PMID, DOI, arXiv ID or title).
    Earlier records win on details, so pass papers in source-priority order."""
    merged, index = [], {}
    for p in papers:
        hit = next((index[i] for i in ids(p) if i in index), None)
        if hit is None:
            merged.append(p)
            hit = p
        else:
            _absorb(hit, p)
        for i in ids(hit) | ids(p):
            index[i] = hit
    return merged
