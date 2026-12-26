"""Review preferences rely solely on publication metadata from the existing searches."""
from datetime import date
from unittest.mock import Mock

import pytest

from digest import openalex, paper, ranking, sources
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
