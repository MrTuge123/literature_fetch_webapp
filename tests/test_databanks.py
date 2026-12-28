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


def test_data_links_go_by_the_shape_of_each_id():
    p = paper.new("PubMed", "Paper", pmid="5", databanks=[
        {"bank": "figshare", "ids": ["10.6084/m9.figshare.1"]},
        {"bank": "RefSeq", "ids": ["GSE217511"]},                        # PubMed's bank name is wrong
        {"bank": "ClinicalTrials.gov", "ids": ["NCT04915924"]},
        {"bank": "GENBANK", "ids": ["QEN95698.1), GII.4_SF (WKD81245), GII.4_SY (AGJ52172.1)"]},
        {"bank": "BioProject", "ids": ["PRJNA1", "PRJNA2", "PRJNA3", "PRJNA4", "PRJNA5"]},
        {"bank": "Dryad", "ids": []},
    ])
    page = "https://pubmed.ncbi.nlm.nih.gov/5/"
    assert paper.data_links(p) == [
        ("figshare 10.6084/m9.figshare.1", "https://doi.org/10.6084/m9.figshare.1"),
        ("RefSeq GSE217511", "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE217511"),
        ("ClinicalTrials.gov NCT04915924", "https://clinicaltrials.gov/study/NCT04915924"),
        ("GENBANK QEN95698.1), GII.4_SF (WKD81245), GII.4…", page),    # not an ID: the PubMed page lists it
        ("BioProject PRJNA1", "https://www.ncbi.nlm.nih.gov/bioproject/PRJNA1"),
        ("BioProject PRJNA2", "https://www.ncbi.nlm.nih.gov/bioproject/PRJNA2"),
        ("BioProject PRJNA3", "https://www.ncbi.nlm.nih.gov/bioproject/PRJNA3"),
        ("BioProject +2 more", page),
        ("Dryad", page),
    ]
    assert paper.data_links(paper.new("arXiv", "Paper", arxiv_id="2601.00001")) == []


def test_chats_show_data_links_only_when_the_setting_is_on(monkeypatch, capsys):
    from digest import notify
    from digest.notify import mail, slack, wecom
    p = paper.new("PubMed", "Paper", pmid="5", authors=["Jo Lee"], databanks=[{"bank": "GEO", "ids": ["GSE1"]}])
    p.update(keyword_hits=[], score=0.7, summary="A summary.")
    sub = {"name": "Test", "days_back": 7}
    monkeypatch.setattr(mail, "destination", lambda cfg: (["test@example.org"], None))
    notify.post([p], {**sub, "outputs": {"email": {"enabled": True}}}, dry_run=True)
    assert "Data links" not in capsys.readouterr().out
    notify.post([p], {**sub, "outputs": {"email": {"enabled": True, "data_links": True}}}, dry_run=True)
    assert "Data links: GEO GSE1 <https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE1>" in capsys.readouterr().out
    url = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE1"
    msg, = mail.build([p], sub)
    assert f'<a href="{url}"' in msg.get_body(("html",)).get_content()
    assert f"Data links: <{url}|GEO GSE1>" in slack.build([p], sub)[0]
    assert f"Data links: [GEO GSE1]({url})" in wecom.build([p], sub)[0]
