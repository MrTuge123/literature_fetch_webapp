"""What each provider is sent: Kimi gets the 'answer without reasoning' switch, Groq never does
(Groq rejects it with 400 "property 'thinking' is unsupported"), and a model that refuses the
switch is asked again without it and remembered."""
import httpx
import pytest
from openai import BadRequestError

from digest import llm, rate_limiter, usage


@pytest.fixture(autouse=True)
def isolate_window(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda seconds: None)
    with rate_limiter.shared(None):
        yield


class FakeClient:
    """Records each request; fails the first one with `first_error` if given."""
    def __init__(self, first_error=None):
        self.requests, self.first_error = [], first_error
        self.chat = self
        self.completions = self

    def create(self, **kw):
        self.requests.append(kw)
        if self.first_error and len(self.requests) == 1:
            raise self.first_error
        msg = type("M", (), {"content": '{"1": 7}'})()
        return type("R", (), {"choices": [type("C", (), {"message": msg, "finish_reason": "stop"})()]})()


def bad_request(text):
    req = httpx.Request("POST", "https://api.example/v1/chat/completions")
    return BadRequestError(text, response=httpx.Response(400, request=req), body=None)


@pytest.fixture
def use(monkeypatch):
    def setup(provider, client):
        monkeypatch.setattr(llm, "_provider", llm.PROVIDERS[provider])
        monkeypatch.setattr(llm, "_client", client)
        monkeypatch.setattr(llm, "_always_thinks", set())
        return client
    return setup


def test_groq_is_never_sent_the_thinking_switch(use):
    client = use("groq", FakeClient())
    assert llm.ask_json("sys", "user", "openai/gpt-oss-120b", thinking=False) == {"1": 7}
    (req,) = client.requests
    assert "extra_body" not in req
    assert req["reasoning_effort"] == "low"                   # Groq's own way to keep reasoning short


def test_kimi_gets_the_thinking_switch_only_when_asked(use):
    client = use("kimi", FakeClient())
    llm.ask_json("sys", "user", "kimi-k2.6", thinking=False)
    llm.ask_json("sys", "user", "kimi-k2.6", thinking=True)
    assert client.requests[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "extra_body" not in client.requests[1]


def test_a_model_that_refuses_the_switch_is_asked_again_and_remembered(use):
    client = use("kimi", FakeClient(first_error=bad_request("property 'thinking' is unsupported")))
    assert llm.ask_json("sys", "user", "some-model", thinking=False) == {"1": 7}
    assert "extra_body" in client.requests[0] and "extra_body" not in client.requests[1]
    llm.ask_json("sys", "user", "some-model", thinking=False)
    assert "extra_body" not in client.requests[2]             # remembered: not tried again
    assert "some-model" in llm._always_thinks


def test_other_bad_requests_still_fail(use):
    use("kimi", FakeClient(first_error=bad_request("context length exceeded")))
    with pytest.raises(BadRequestError):
        llm.ask_json("sys", "user", "kimi-k2.6", thinking=False)


def test_usage_counts_sdk_retries_and_reported_tokens(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after-ms": "1"}, json={"error": "rate limited"})
        tokens = {"prompt_tokens": 15, "completion_tokens": 5, "total_tokens": 20,
                  "prompt_tokens_details": {"cached_tokens": 3}} if len(calls) == 2 else None
        return httpx.Response(200, json={"choices": [{"message": {"content": "answer"},
                                                     "finish_reason": "stop"}], "usage": tokens})

    monkeypatch.setattr(llm, "_provider", llm.PROVIDERS["groq"])
    monkeypatch.setattr(llm, "_client", None)
    monkeypatch.setattr(llm.env, "get", lambda key: "mock-key")
    monkeypatch.setattr(llm, "DefaultHttpxClient",
                        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(respond), **kwargs))
    with llm._llm(), usage.capture() as measurement:
        assert llm.ask("sys", "user", "openai/gpt-oss-120b") == "answer"
        assert llm.ask("sys", "user", "openai/gpt-oss-120b") == "answer"
    report = measurement.snapshot(None)
    assert report["api_calls"] == {"groq": 3}
    assert report["input_tokens"] == 15 and report["output_tokens"] == 5
    assert report["cached_input_tokens"] == 3 and report["llm_responses_without_usage"] == 1


def quota_error(kind, delay):
    req = httpx.Request("POST", "https://api.example/v1/chat/completions")
    return llm.RateLimitError(f"org_private ({kind}): Limit 200000, Used 199344, Requested 7329",
                              response=httpx.Response(429, request=req, headers={"retry-after": delay}),
                              body=None)


@pytest.mark.parametrize("kind,delay", [("TPD", "2882.736"), ("TPD", "10"), ("TPM", "101")])
def test_defers_without_sleep_or_fallback(use, kind, delay, monkeypatch, capsys):
    client = use("groq", FakeClient(quota_error(kind, delay)))
    monkeypatch.setattr(llm.time, "sleep", lambda _: pytest.fail("unexpected wait"))
    with usage.capture() as stats, pytest.raises(rate_limiter.Deferred):
        llm.ask_json("sys", "user", "model")
    assert stats.groq_rate_limits == 1 and len(client.requests) == 1
    log = capsys.readouterr().out
    assert "org_private" not in log and '"requested": 7329' in log and '"action": "defer"' in log


def test_short_minute_limit_retries_once(use):
    client = use("groq", FakeClient(quota_error("TPM", "1.5")))
    with usage.capture() as stats:
        assert llm.ask_json("sys", "user", "model") == {"1": 7}
    assert len(client.requests) == 2 and stats.groq_wait_ms == 1500
