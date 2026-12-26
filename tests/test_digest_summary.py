"""Offline checks for summary generation and delivery formatting."""
from unittest.mock import Mock

import pytest

from digest import llm, notify, paper, summarizer
from digest.notify import mail, slack, wecom

EN = {"takeaway": "Shorter routes saved time.", "introduction": "How long do trips take?",
      "methods": "Methods: Researchers timed\n100 trips.", "results": "Riders saved 2.3 minutes.",
      "conclusion": "Routes may affect journey time."}
ZH = {"takeaway": "较短的路线节省了时间。", "introduction": "行程需要多长时间？",
      "methods": "方法：研究人员记录了100次行程的耗时。", "results": "乘客节省了2.3分钟。",
      "conclusion": "路线可能影响出行时间。"}
PARAGRAPH = ("How long do trips take? Researchers timed 100 trips. Riders saved 2.3 minutes. "
             "Routes may affect journey time.")
SUB = {"name": "Test", "days_back": 7}


def candidate(title="Journey times", **kwargs):
    p = paper.new("PubMed", title, abstract="An abstract.", authors=["Jo Lee"], **kwargs)
    p.update(keyword_hits=[], score=0.7)
    return p


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setattr(summarizer, "_cache", {})
    monkeypatch.setattr(summarizer, "_zh_cache", {})
    mock = Mock()
    monkeypatch.setattr(llm, "ask_json", mock)
    return mock


def test_bilingual_paragraph_and_takeaway_are_cached_together(ask):
    ask.side_effect = [{"summaries": {"1": EN}}, {"1": ZH}]
    for _ in range(2):
        p = candidate()
        assert summarizer.summarize_all([p], "model") is None
        assert summarizer.translate_all([p], None, "model") is None
        assert p["takeaway"] == EN["takeaway"] and p["summary"] == PARAGRAPH
        assert p["takeaway_zh"] == ZH["takeaway"]
        assert p["summary_zh"] == "行程需要多长时间？研究人员记录了100次行程的耗时。乘客节省了2.3分钟。路线可能影响出行时间。"
    assert ask.call_count == 2


def test_retry_only_incomplete_entries_and_preserve_overview(ask):
    papers = [candidate("A"), candidate("B")]
    ask.side_effect = [
        {"summaries": {"1": EN, "2": {**EN, "results": "One sentence. Another one."}}, "overview": "Both."},
        {**EN, "takeaway": "Second takeaway."},
        {"1": ZH, "2": {"methods": "Incomplete"}, "overview": "两篇。"},
        {"1": {**ZH, "takeaway": "第二条要点。"}},
    ]
    assert summarizer.summarize_all(papers, "model") == "Both."
    assert summarizer.translate_all(papers, "Both.", "model") == "两篇。"
    assert ask.call_count == 4
    assert [p["takeaway"] for p in papers] == [EN["takeaway"], "Second takeaway."]
    assert [p["takeaway_zh"] for p in papers] == [ZH["takeaway"], "第二条要点。"]


def test_no_fabricated_takeaway_for_missing_or_unusable_abstract(ask):
    p = candidate()
    p["abstract"] = ""
    summarizer.summarize_all([p], "model")
    ask.assert_not_called()
    assert p["summary"] == summarizer.NO_ABSTRACT
    assert "Major Takeaway" not in mail._paper_html(1, p)
    p = candidate()
    ask.return_value = {"summaries": {}}
    summarizer.summarize_all([p], "model")
    assert p["summary"] == summarizer.UNAVAILABLE and not p.get("takeaway")


def test_mail_byline_labels_takeaway_order_and_legacy_paragraph():
    p = candidate(publication_types=["Review"])
    p.update(takeaway="A < B & C", summary=PARAGRAPH, takeaway_zh="中文要点。", summary_zh="中文摘要。")
    legacy = candidate("Earlier paper")
    legacy["summary"] = "An old paragraph."
    msg, = mail.build([p, legacy], SUB)
    for part, escaped in [("html", "A &lt; B &amp; C"), ("plain", "A < B & C")]:
        body = msg.get_body((part,)).get_content()
        assert body.index("Jo Lee") < body.index("Literature Review") < body.index("Major Takeaway")
        assert body.index(escaped) < body.index("中文要点。") < body.index(PARAGRAPH)
        assert body.count("Major Takeaway") == 1
        assert "Not tagged as literature review" in body and "An old paragraph." in body
    for channel in (slack, wecom):
        text = channel.build([p], SUB)[0]
        assert text.index("Literature Review") < text.index("Major Takeaway") < text.index(PARAGRAPH)


def test_english_only_delivery_hides_both_translations(monkeypatch, capsys):
    p = candidate()
    p.update(summary=PARAGRAPH, takeaway=EN["takeaway"], summary_zh="中文摘要。", takeaway_zh="中文要点。")
    monkeypatch.setattr(mail, "destination", lambda cfg: (["test@example.org"], None))
    notify.post([p], {**SUB, "outputs": {"email": {"enabled": True}}}, dry_run=True)
    preview = capsys.readouterr().out
    assert EN["takeaway"] in preview and "中文" not in preview
    assert p["takeaway_zh"] == "中文要点。"
