import pytest

from digest import llm, rate_limiter, relevance, sources, summarizer
from digest.checkpoint import Checkpoint
from digest.pipeline import run_subscriber
from tests.test_pipeline import FakeSecrets, FakeStore, prefs, world  # noqa: F401


def test_cold_resume_skips_search_and_finished_scores(dynamo_table, world, monkeypatch):
    settings = prefs()
    settings.ranking.relevance_batch = 1
    state = {}
    real = llm.ask_json

    def pause_second(*args, **kwargs):
        if world["llm_batches"]:
            raise rate_limiter.Deferred("daily limit")
        return real(*args, **kwargs)

    monkeypatch.setattr(llm, "ask_json", pause_second)
    store = FakeStore()
    with pytest.raises(rate_limiter.Deferred):
        run_subscriber(settings, store, FakeSecrets(), progress=state)
    assert not store.saved and not world["slack"]
    Checkpoint(dynamo_table, settings, "week", False).save(state)
    monkeypatch.setattr(sources, "search_all", lambda *_: pytest.fail("repeated search"))
    monkeypatch.setattr(llm, "ask_json", real)
    monkeypatch.setattr(relevance, "_cache", {})
    restored = Checkpoint(dynamo_table, settings, "week", False).load()
    assert run_subscriber(settings, store, FakeSecrets(), progress=restored) == []
    assert len(world["llm_batches"]) == 3 and len(world["slack"]) == 1


def test_chunked_snapshot_is_scoped_to_week_settings_and_mode(dynamo_table, monkeypatch):
    settings = prefs()
    monkeypatch.setattr("digest.checkpoint.CHUNK", 10)
    state = {"papers": [{"summary": "test", "summary_zh": "文本"}], "overview": "done"}
    checkpoint = Checkpoint(dynamo_table, settings, "week", False)
    checkpoint.save(state)
    assert checkpoint.load() == state
    assert Checkpoint(dynamo_table, settings, "week", True).load() == {}
    assert Checkpoint(dynamo_table, settings, "other", False).load() == {}
    settings.max_papers = 3
    assert Checkpoint(dynamo_table, settings, "week", False).load() == {}


def test_summary_resume_skips_completed_paper(monkeypatch):
    papers = [{"title": "first", "abstract": "abc", "summary": "saved"},
              {"title": "second", "abstract": "def"}]
    monkeypatch.setattr(summarizer, "_cache", {})
    def batch(all_papers, todo, *args):
        assert todo == [papers[1]]
        todo[0]["summary"] = "next"
        return "overview"
    monkeypatch.setattr(summarizer, "_summarize_batch", batch)
    assert summarizer.summarize_all(papers, "model") == "overview"
    assert [p["summary"] for p in papers] == ["saved", "next"]
