"""Per-paper takeaways and four-sentence paragraphs, a digest overview and optional
Simplified Chinese translations. Batch first, then retry only missing papers."""
import json
import re

from openai import OpenAIError

from digest import llm
from digest import paper as _paper
from digest.notify.format import period

SYSTEM = ("You are an expert in the given field writing summaries of new papers for a literature digest "
          "read by researchers. Use only what the titles and abstracts say; never add facts, numbers or claims.")
ZH_SYSTEM = ("You translate short scientific summaries into Simplified Chinese for Chinese-speaking "
             "researchers. Be accurate and natural, and don't add or drop details.")
OVERVIEW_SYSTEM = ("You are an expert in the given field writing the opening paragraph of a literature "
                   "digest read by researchers: a picture of the recent literature in their area. "
                   "Be accurate and concise; use only what the titles, abstracts and summaries say.")
STYLE = ("Start directly with the content (not 'This paper', 'The authors' or 'These papers'). "
         "No hype words (novel, groundbreaking, cutting-edge), no markdown.")
FIELDS = ("takeaway", "introduction", "methods", "results", "conclusion")
SUMMARY_SHAPE = {field: "..." for field in FIELDS}
SUMMARY_RULES = (
    "Write exactly one complete sentence per field, with no headings, labels or lists. "
    "The takeaway stands alone. The other four sentences must read together as one natural "
    "paragraph of at most 90 words, with smooth transitions.\n"
    "takeaway: the most useful finding or message in at most 22 words.\n"
    "introduction: the question or gap motivating the work.\n"
    "methods: how the question was studied, including the data or model when given.\n"
    "results: the strongest evidence, including a key number if available.\n"
    "conclusion: what that evidence supports and its limits, without repeating the takeaway.\n"
    "For reviews, describe the evidence covered and the synthesis. If details or results are "
    "missing, state what is unknown rather than inventing a study or findings. Preserve uncertainty. "
    + STYLE + " Spell out unfamiliar abbreviations on first use.")
OVERVIEW_RULES = (
    "one paragraph of 4-6 sentences (at most 160 words), plain text, about the research landscape, "
    "not a list of papers:\n"
    "1. The general focus: what the relevant papers found in this period are mostly about, as a whole. "
    "Name the 2-3 main research directions they cluster into (a method family, disease or biological "
    "system, data type) with rough counts where clear, e.g. 'about ten papers apply graph attention "
    "networks to spatial transcriptomics'. Base this on ALL the relevant papers listed, not only the "
    "selected ones.\n"
    "2. A notable trend within it (a method or question that keeps coming up, or a shift in focus), "
    "only if the list clearly shows one.\n"
    "3. Why the selected papers were picked and which of those directions they represent, citing them "
    "by number, e.g. (#2, #4). They ranked highest on fit to the readers' interest, author and journal "
    "impact, and keyword matches. Don't describe their methods or results: the summary under each "
    "paper does that.\n"
    "Don't give numbers from individual papers. If the papers don't share a clear focus, say they are "
    "spread out and name the areas; never invent a theme. Avoid generic framings such as 'advances in', "
    "'highlight the potential of', 'diverse applications'. " + STYLE)
OVERVIEW_POOL_MAX = 60      # most other relevant titles shown to Kimi for the overview
ZH_RULES = ("Keep gene, protein and drug names, abbreviations (e.g. TNBC, PD-1) and numbers exactly "
            "as written.")
NO_ABSTRACT = "No abstract available."
RATE_LIMITED = "Summary unavailable (rate limited)."
UNAVAILABLE = "Summary unavailable."
_cache = {}          # (paper key, model, interest) -> (takeaway, paragraph)
_zh_cache = {}       # (model, title, takeaway, paragraph) -> translated pair


def interest(sub):
    """The readers' research interest, for judging relevance and tailoring summaries: their
    interest: (plain English), else topic: or query:, plus key_words."""
    if not sub:
        return ""
    text = sub.get("interest") or sub.get("topic") or sub.get("query") or ""
    words = (sub.get("ranking") or {}).get("key_words") or []
    return text + (f" (keywords: {', '.join(words)})" if words else "")


def _readers(sub):
    if not sub:
        return ""
    when = f", papers from {period(sub)}" if sub.get("days_back") else ""
    return f"Digest for: {sub.get('name')}{when}\nReaders' research interest: {interest(sub)}\n\n"


def _key(paper, model, sub):
    return (_paper.key(paper), model, interest(sub))


def _usable(summary):
    return bool(summary) and summary not in (NO_ABSTRACT, RATE_LIMITED, UNAVAILABLE)


def _text(v):
    """v stripped if it's a non-empty string, else None (for values out of Kimi's JSON)."""
    return v.strip() if isinstance(v, str) and v.strip() else None


def _summary_pair(value, *, chinese=False):
    """Validate the five parts before caching. Keep field names out of the rendered paragraph."""
    if not isinstance(value, dict):
        return None
    sentences = []
    for field in FIELDS:
        text = _text(value.get(field))
        if not text:
            return None
        text = re.sub(r"^(?:major takeaway|takeaway|introduction|methods?|results?|conclusions?|"
                      r"核心要点|要点|背景|引言|方法|结果|结论)\s*[:：]\s*", "", text, flags=re.I)
        text = " ".join(text.split())
        if not text:
            return None
        if text[-1] not in ".?!。？！":
            text += "。" if chinese else "."
        sentences.append(text)
    return sentences[0], ("" if chinese else " ").join(sentences[1:])


def _landscape(papers, pool, sub):
    """For the overview: how many candidates there were and the titles of the other relevant ones.
    Relevant = Kimi relevance at or above overview_min_relevance (all candidates if unscored)."""
    if not pool:
        return ""
    chosen = {id(p) for p in papers}
    rest = [p for p in pool if id(p) not in chosen]
    cutoff = (sub or {}).get("overview_min_relevance", 5)
    scored = any(p.get("relevance") is not None for p in pool)
    if scored:
        rest = [p for p in rest if p.get("relevance") is not None and p["relevance"] >= cutoff]
        which = f"judged relevant to the readers (relevance {cutoff}/10 or more)"
    else:
        which = "found"
    shown = rest[:OVERVIEW_POOL_MAX]
    head = (f"\n\nThe selected papers above are the top {len(papers)} of {len(pool)} candidates found "
            f"in {period(sub) if sub and sub.get('days_back') else 'this period'}. "
            f"{len(rest) + len(papers)} candidates were {which}; the other "
            f"{len(rest)} are listed here by title (best ranked first"
            + (f", first {len(shown)} shown" if len(shown) < len(rest) else "") + "):\n")
    return head + "\n".join(f"- {p['title']}" for p in shown)


# ---------- English: batched ----------

def summarize_all(papers, model, sub=None, pool=None):
    """Set p["summary"] on every paper and return the digest's overview: None for a single paper
    (its own summary says it all) or if Kimi fails (the digest then goes out without it).
    pool: every ranked candidate (best first), so the overview can describe the wider literature.
    Normally one Kimi call; papers it misses are summarized one call each."""
    want_overview = len(papers) >= 2
    todo = []
    for p in papers:
        if not p["abstract"]:
            p["summary"] = NO_ABSTRACT
            p.pop("takeaway", None)
        elif _usable(p.get("summary")):
            continue  # completed before an hourly pause
        elif _key(p, model, sub) in _cache:
            p["takeaway"], p["summary"] = _cache[_key(p, model, sub)]
        else:
            p["summary"] = None
            todo.append(p)
    text = None
    if todo:
        try:
            text = _summarize_batch(papers, todo, model, sub, want_overview, pool)
        except (llm.RateLimited, OpenAIError, ValueError) as e:
            print(f"  Batched summaries failed ({e}); summarizing one paper at a time.")
    for p in todo:
        if p["summary"] is None:
            p["summary"] = summarize(p, model, sub)
    if want_overview and not text:
        text = overview(papers, model, sub, pool)
    return text


def _summarize_batch(papers, todo, model, sub, want_overview, pool=None):
    """One call for the summaries of `todo` (and the overview of all `papers`). Returns the overview."""
    items = []
    for i, p in enumerate(papers, 1):
        if p in todo:
            items.append(f"[{i}] Title: {p['title']}\nAbstract: {p['abstract']}")
        elif _usable(p["summary"]):
            items.append(f"[{i}] Title: {p['title']}\nSummary (already written): {p['summary']}")
        else:
            items.append(f"[{i}] Title: {p['title']}\n(no abstract)")
    nums = [str(papers.index(p) + 1) for p in todo]
    task = (f"For each of papers {', '.join(nums)}, write a summary: {SUMMARY_RULES}\n\n")
    shape = {"summaries": {nums[0]: SUMMARY_SHAPE}}
    if want_overview:
        task += f"Also write the overview that opens the digest: {OVERVIEW_RULES}\n\n"
        shape["overview"] = "..."
    reply = llm.ask_json(
        SYSTEM,
        _readers(sub) + "Selected papers:\n\n" + "\n\n".join(items)
        + (_landscape(papers, pool, sub) if want_overview else "") + "\n\n" + task
        + "Reply with JSON only: " + json.dumps(shape) + ", with one summary per paper number listed above.",
        model)
    summaries = reply.get("summaries") if isinstance(reply.get("summaries"), dict) else {}
    for n, p in zip(nums, todo):
        pair = _summary_pair(summaries.get(n))
        if pair:
            _cache[_key(p, model, sub)] = pair
            p["takeaway"], p["summary"] = pair
    missed = sum(p["summary"] is None for p in todo)
    if missed:
        print(f"  {llm.name()}'s reply left out {missed} summar{'y' if missed == 1 else 'ies'}; writing them one by one.")
    return _text(reply.get("overview")) if want_overview else None


# ---------- English: one at a time (fallbacks) ----------

def summarize(paper, model, sub=None):
    """Set the takeaway and return the paragraph for a single paper."""
    if not paper["abstract"]:
        return NO_ABSTRACT
    key = _key(paper, model, sub)
    if key not in _cache:
        try:
            reply = llm.ask_json(
                SYSTEM,
                (f"Readers' research interest: {interest(sub)}\n\n" if sub else "")
                + f"Title: {paper['title']}\n\nAbstract: {paper['abstract']}\n\n"
                f"{SUMMARY_RULES} Reply with JSON only: {json.dumps(SUMMARY_SHAPE)}",
                model)
            pair = _summary_pair(reply)
            if not pair:
                return UNAVAILABLE
            _cache[key] = pair
        except llm.RateLimited:
            return RATE_LIMITED
        except (OpenAIError, ValueError):
            return UNAVAILABLE
    paper["takeaway"], paragraph = _cache[key]
    return paragraph


def overview(papers, model, sub=None, pool=None):
    """The digest's overview from the papers' titles and summaries (and the other relevant
    candidates' titles in pool); None for a single paper or if Kimi fails."""
    if len(papers) < 2:
        return None
    items = [f"{i}. {p['title']}" + (f"\n   {p['summary']}" if _usable(p.get("summary")) else "")
             for i, p in enumerate(papers, 1)]
    try:
        return llm.ask(
            OVERVIEW_SYSTEM,
            _readers(sub) + "Selected papers:\n\n" + "\n\n".join(items) + _landscape(papers, pool, sub)
            + f"\n\nWrite {OVERVIEW_RULES} Reply with the paragraph only.",
            model)
    except (llm.RateLimited, OpenAIError, ValueError) as e:
        print(f"  Overview skipped ({e})")
        return None


# ---------- Chinese ----------

def _translation_key(p, model):
    return model, p["title"], p.get("takeaway"), p["summary"]


def _translate_batch(todo, overview_text, model):
    """Use the same five fields for a batch and for a single missing translation."""
    items = {n: {"title": p["title"], "takeaway": p["takeaway"], "paragraph": p["summary"]}
             for n, p in todo.items()}
    shape = {next(iter(todo)): SUMMARY_SHAPE} if todo else {}
    if overview_text:
        items["overview"] = overview_text
        shape["overview"] = "..."
    reply = llm.ask_json(
        ZH_SYSTEM,
        "Translate each takeaway and its four-sentence paragraph into Simplified Chinese. "
        "Use the title for context only. Translate each sentence into exactly one sentence, "
        "in order, without labels or headings. Translate the overview as a separate string if present. "
        + ZH_RULES + "\n" + json.dumps(items, ensure_ascii=False)
        + "\nReply with JSON only, one entry per input key, following this example: " + json.dumps(shape),
        model)
    for n, p in todo.items():
        pair = _summary_pair(reply.get(n), chinese=True)
        if pair:
            _zh_cache[_translation_key(p, model)] = pair
            p["takeaway_zh"], p["summary_zh"] = pair
    return _text(reply.get("overview")) if overview_text else None


def translate_all(papers, overview_text, model, sub=None):
    """Translate the overview and summaries together, retrying only missing entries."""
    todo = {}
    for i, p in enumerate(papers, 1):
        if p.get("summary_zh") or not _usable(p.get("summary")):
            continue
        key = _translation_key(p, model)
        if key in _zh_cache:
            p["takeaway_zh"], p["summary_zh"] = _zh_cache[key]
        elif p.get("takeaway"):
            todo[str(i)] = p
        else:
            # A checkpoint from before takeaways contains only a plain paragraph.
            p["summary_zh"] = to_chinese(p, model, sub)
    if not todo and not overview_text:
        return None
    overview_zh = None
    try:
        overview_zh = _translate_batch(todo, overview_text, model)
    except (llm.RateLimited, OpenAIError, ValueError):
        print("Batched Chinese translation failed; translating one at a time.")
    for p in todo.values():
        if not p.get("summary_zh"):
            p["summary_zh"] = to_chinese(p, model, sub)
    if overview_text and not overview_zh:
        overview_zh = translate_zh(overview_text, model)
    return overview_zh


def translate_zh(text, model, title=None, abstract=None):
    """text in Simplified Chinese, or None if Kimi fails (the English then goes out alone).
    title and abstract (optional) give Kimi context for the terms; only the summary is translated."""
    try:
        return llm.ask(
            ZH_SYSTEM,
            (f"Title: {title}\n\n" if title else "")
            + (f"Abstract (context only, don't translate): {abstract[:2500]}\n\n" if abstract else "")
            + f"Summary: {text}\n\n"
            f"Translate the summary into Simplified Chinese. {ZH_RULES} Reply with the translation only.",
            model)
    except (llm.RateLimited, OpenAIError, ValueError) as e:
        print(f"  Chinese translation skipped ({e})")
        return None


def to_chinese(paper, model, sub=None):
    """One paper's English summary in Simplified Chinese, or None when there's nothing to translate
    or Kimi fails."""
    if not _usable(paper.get("summary")):
        return None
    key = _translation_key(paper, model)
    if key not in _zh_cache:
        if paper.get("takeaway"):
            try:
                _translate_batch({"1": paper}, None, model)
            except (llm.RateLimited, OpenAIError, ValueError):
                return None
            return paper.get("summary_zh")
        zh = translate_zh(paper["summary"], model, title=paper["title"], abstract=paper.get("abstract"))
        if zh is None:
            return None
        _zh_cache[key] = (None, zh)
    paper["takeaway_zh"], paragraph = _zh_cache[key]
    return paragraph
