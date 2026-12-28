"""PubMed's data links (Secondary Source IDs): read from the record the search already fetches,
merged across sources and runs, and never invented for papers PubMed didn't describe."""
from unittest.mock import Mock

from digest import history, paper
from digest.sources import pubmed

RECORDS = b"""<PubmedArticleSet>
  <PubmedArticle><MedlineCitation><PMID>1</PMID><Article><ArticleTitle>With data</ArticleTitle>
    <DataBankList CompleteYN="Y">
      <DataBank><DataBankName>GEO</DataBankName>
        <AccessionNumberList><AccessionNumber>GSE1</AccessionNumber><AccessionNumber> GSE2 </AccessionNumber>
        </AccessionNumberList></DataBank>
      <DataBank><DataBankName>ClinicalTrials.gov</DataBankName>
        <AccessionNumberList><AccessionNumber>NCT01</AccessionNumber></AccessionNumberList></DataBank>
    </DataBankList></Article></MedlineCitation></PubmedArticle>
  <PubmedArticle><MedlineCitation><PMID>2</PMID><Article><ArticleTitle>Without</ArticleTitle>
    </Article></MedlineCitation></PubmedArticle>
</PubmedArticleSet>"""


def test_pubmed_reads_data_links_from_the_fetched_record(monkeypatch):
    monkeypatch.setattr(pubmed.env, "get", lambda key: None)
    monkeypatch.setattr(pubmed.requests, "post", lambda *a, **kw: Mock(content=RECORDS))
    with_data, without = pubmed.fetch_details(["1", "2"])
    assert with_data["databanks"] == [{"bank": "GEO", "ids": ["GSE1", "GSE2"]},
                                      {"bank": "ClinicalTrials.gov", "ids": ["NCT01"]}]
    assert without["databanks"] == []                   # PubMed lists none


def test_other_sources_leave_data_links_unknown_until_pubmed_adds_them():
    other = paper.new("Europe PMC", "Same paper", doi="10.1/a")
    assert other["databanks"] is None
    (merged,) = paper.merge([other, paper.new("PubMed", "Same paper", doi="10.1/a", databanks=[])])
    assert merged["databanks"] == []
    (merged,) = paper.merge([paper.new("PubMed", "Same paper", doi="10.1/a", databanks=[{"bank": "PDB", "ids": ["1ABC"]}]),
                             paper.new("Europe PMC", "Same paper", doi="10.1/a")])
    assert merged["databanks"] == [{"bank": "PDB", "ids": ["1ABC"]}]


def test_records_saved_before_the_flags_stay_unknown():
    old = {"title": "x", "ids": ["10.1/x"], "first_seen": "2026-01-01", "last_seen": "2026-01-01",
           "posted_at": None}
    merged = history._merge(old, {**old, "last_seen": "2026-02-01"})
    assert "review_tagged" not in merged and "databanks" not in merged
    merged = history._merge(old, {**old, "last_seen": "2026-02-01", "review_tagged": False, "databanks": []})
    assert merged["review_tagged"] is False and merged["databanks"] == []
    merged = history._merge({**old, "review_tagged": True}, {**old, "last_seen": "2026-02-01", "review_tagged": False})
    assert merged["review_tagged"] is True              # a newer run without the label keeps it
