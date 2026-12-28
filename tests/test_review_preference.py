"""Review preferences rely solely on publication metadata from the existing searches."""
from datetime import date
from unittest.mock import Mock

import pytest

from digest import openalex, paper, ranking, relevance, sources
from digest.sources import europepmc, pubmed, semantic_scholar


def test_sources_read_review_labels_from_existing_responses(monkeypatch):
    monkeypatch.setattr(pubmed.env, "get", lambda key: None)
    response = Mock()
    monkeypatch.setattr(pubmed.requests, "post", lambda *a, **kw: response)
    monkeypatch.setattr(pubmed.requests, "get", lambda *a, **kw: response)
    response.content = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation>
      <PMID>1</PMID><Article><ArticleTitle>Study</ArticleTitle><PublicationTypeList>
      <PublicationType>Journal Article</PublicationType><PublicationType>Systematic Review</PublicationType>
      </PublicationTypeList></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"""
    assert pubmed.fetch_details(["1"])[0]["review_tagged"]

    response.json.return_value = {"resultList": {"result": [
        {"title": "A", "pubTypeList": {"pubType": ["Journal Article", "scoping review"]}},
        {"title": "B", "pubType": "journal article; review"},
    ]}}
    assert [p["review_tagged"] for p in europepmc.search({}, "x", date.today(), 2)] == [True, True]
    response.json.return_value = {"data": [
        {"title": "A", "publicationTypes": ["JournalArticle", "MetaAnalysis"]},
        {"title": "A literature review", "publicationTypes": None},
    ]}
    assert [p["review_tagged"] for p in semantic_scholar.search({}, "x", date.today(), 2)] == [True, False]

    monkeypatch.setattr(openalex, "_get", lambda *a, **kw: {"results": [
        {"type": "review", "display_name": "A"}, {"type": "peer-review", "display_name": "B"},
    ]})
    assert [p["review_tagged"] for p in sources.openalex.search({}, "x", date.today(), 2)] == [True, False]


def test_review_tag_survives_merge_and_openalex_enrichment(monkeypatch):
    first = paper.new("PubMed", "A", doi="10.1/a")
    duplicate = paper.new("Europe PMC", "A", doi="10.1/a", publication_types=["Network Meta-Analysis"])
    preprint = paper.new("arXiv", "B", arxiv_id="2601.12345")
    papers = paper.merge([first, duplicate, preprint])
    assert [p["review_tagged"] for p in papers] == [True, False]
    monkeypatch.setattr(openalex, "_lookup_works", lambda ps: {
        paper.key(first): {"type": "article"}, paper.key(preprint): {"type": "review"},
    })
    openalex.enrich(papers)
    assert [p["review_tagged"] for p in papers] == [True, True]


@pytest.mark.parametrize("preference,expected,passes", [
    ("less", 0.47, False), ("neutral", 0.55, False), ("more", 0.63, True),
])
def test_weight_applies_only_to_relevance_and_threshold(preference, expected, passes):
    review = paper.new("PubMed", "A", publication_types=["Review"])
    review["relevance"] = 8
    ordinary = paper.new("arXiv", "A review of the literature", publication_types=None)
    ordinary["relevance"] = 8
    rank = {"review_preference": preference, "min_relevance": 9}
    for _ in range(2):  # resumed jobs must not compound the multiplier
        ranking.rank_papers([review, ordinary], rank)
        assert review["score"] == expected and review["passed"] is passes
        assert ordinary["score"] == 0.55 and not ordinary["passed"]
        assert review["relevance"] == ordinary["relevance"] == 8


def test_no_guessing_or_clipping_and_exclusion_overrides_preferred_papers():
    review = paper.new("PubMed", "A", authors=["Lee"], journal="J", publication_types=["Review"])
    assert ranking.adjusted_relevance(review, {"review_preference": "more"}) is None
    review["relevance"] = 10
    assert ranking.adjusted_relevance(review, {"review_preference": "more"}) == 12
    assert ranking.adjusted_relevance(review, {}) == 10
    assert not ranking.passes_filters(review, {"review_preference": "none", "preferred_authors": ["Lee"],
                                              "preferred_journals": ["J"]})
    assert not paper.has_review_type(["book-review", "Peer Review", "Review Literature as Topic"])


def test_search_preview_removes_only_tagged_reviews_after_merging(monkeypatch):
    sub = {"sources": {k: {"enabled": True, "query": "x"} for k in ("pubmed", "europepmc")},
           "ranking": {"review_preference": "none"}, "days_back": 7}
    monkeypatch.setattr(pubmed, "search", lambda *args: [paper.new("PubMed", "A", doi="10.1/a"),
                                                         paper.new("PubMed", "Review", doi="10.1/b")])
    monkeypatch.setattr(europepmc, "search", lambda *args: [
        paper.new("Europe PMC", "A", doi="10.1/a", publication_types=["Review"])])
    papers, report = sources.search_all(sub)
    assert [p["doi"] for p in papers] == ["10.1/b"]
    assert report == {"PubMed": 2, "Europe PMC": 1}


def scored(title, review, rel, h, citedness, **kw):
    p = paper.new("PubMed", title, publication_types=["Review"] if review else [], **kw)
    p.update(relevance=rel, oa_matched=True, top_author={"name": "A", "h": h, "role": "first"},
             source={"name": "J", "citedness": citedness}, keyword_hits=[], score=0.5)
    return p


def test_reviews_meet_their_own_minimums_where_set():
    rank = {"min_relevance": 5, "min_author_h_index": 10, "min_journal_citedness": 2,
            "review_min_relevance": 7, "review_min_journal_citedness": 5}      # h-index: same as articles
    assert ranking.passes_filters(scored("Article", False, 6, 12, 3), rank)       # article minimums only
    assert not ranking.passes_filters(scored("Review", True, 6, 12, 6), rank)     # relevance 6 < 7
    assert not ranking.passes_filters(scored("Review", True, 8, 12, 3), rank)     # citedness 3 < 5
    assert not ranking.passes_filters(scored("Review", True, 8, 9, 6), rank)      # h-index 9 < articles' 10
    assert ranking.passes_filters(scored("Review", True, 8, 12, 6), rank)
    looser = {**rank, "review_min_relevance": 2, "review_min_journal_citedness": 1}
    assert ranking.passes_filters(scored("Review", True, 3, 12, 1.5), looser)     # can be looser than articles
    preferred = scored("Review", True, 1, 0, 0, authors=["Lee"])
    assert ranking.passes_filters(preferred, {**rank, "preferred_authors": ["Lee"]})
    preprint = scored("Review", True, 8, 12, 0, preprint=True)
    assert ranking.passes_filters(preprint, rank)                                 # no journal to hold to it
    assert ranking.minimums(scored("Review", True, 8, 12, 6), {}) == {
        "min_relevance": 0, "min_author_h_index": 0, "min_journal_citedness": 0}


def test_a_reviews_own_relevance_minimum_uses_the_score_shown():
    review = paper.new("PubMed", "Review", publication_types=["Review"])
    review.update(relevance=8, score=0.5, keyword_hits=[])
    less = {"review_preference": "less", "min_relevance": 7}
    assert not ranking.passes_filters(review, less)                               # 8 x 0.8 = 6.4 < 7
    assert ranking.passes_filters(review, {**less, "review_min_relevance": 7})    # its own minimum: 8 >= 7
    assert relevance.wanted({"relevance_weight": 0, "review_min_relevance": 6})   # still scored
    assert not relevance.wanted({"relevance_weight": 0, "review_min_relevance": None})
