"""The LLM (any OpenAI-compatible API): one client and rate-limit retries for every use.

config.yaml's provider: picks the API; model: picks the model on it.
    kimi   Moonshot (MOONSHOT_API_KEY), e.g. model: kimi-k2.6
    groq   Groq (GROQ_API_KEY), e.g. model: openai/gpt-oss-120b
Groq's free tier caps tokens per minute (tpm below, 8K for gpt-oss-120b) and counts each request's
max_tokens against it, so on Groq max_tokens is shrunk to fit what's left after the prompt."""
import json
import math
import os
import re
import time

import yaml
from openai import BadRequestError, DefaultHttpxClient, OpenAI, RateLimitError

from digest import env, rate_limiter, usage

PROVIDERS = {
    "kimi": {"name": "Kimi", "key": "MOONSHOT_API_KEY", "base_url": "https://api.moonshot.ai/v1",
             "thinking_toggle": True},     # accepts {"thinking": {"type": "disabled"}}
    "groq": {"name": "Groq", "key": "GROQ_API_KEY", "base_url": "https://api.groq.com/openai/v1",
             "tpm": 8000, "reasoning_effort": "low"},
}
CHARS_PER_TOKEN = 3.5           # rough prompt size estimate (English); kept low to err on the safe side

_client = None
_always_thinks = set()           # models that refused thinking=False (they answer with reasoning)
_provider = None


class RateLimited(RuntimeError):
    pass


def provider():
    """This run's provider settings (config.yaml's provider:, default kimi; LLM_PROVIDER overrides)."""
    global _provider
    if _provider is None:
        name = os.getenv("LLM_PROVIDER")
        if not name:
            try:
                with open("config.yaml") as f:
                    name = (yaml.safe_load(f) or {}).get("provider")
            except OSError:
                pass
        name = (name or "kimi").lower()
        if name not in PROVIDERS:
            raise ValueError(f"unknown provider {name!r} (use one of: {', '.join(PROVIDERS)})")
        _provider = PROVIDERS[name]
    return _provider


def name():
    return provider()["name"]


def _llm():
    global _client
    if _client is None:
        p = provider()
        key = env.get(p["key"])
        if not key:
            raise RuntimeError(f"{p['key']} is missing from the configured secrets backend.")
        # A request hook also sees the SDK's internal retries.
        http_client = DefaultHttpxClient(event_hooks={"request": [
            lambda request: usage.record_call(p["name"].lower()),
        ]})
        options = {"max_retries": 0} if p["name"] == "Groq" else {}
        _client = OpenAI(api_key=key, base_url=p["base_url"], http_client=http_client, **options)
    return _client


def _prompt_tokens(system, user):
    # Include message framing. UTF-8 bytes make non-ASCII text less likely to be undercounted.
    return math.ceil(len((system + user).encode()) / CHARS_PER_TOKEN) + 100


def _options(model, system, user, max_tokens):
    """Extra request options for this provider: max_tokens (fitted to Groq's per-minute budget)
    and a lower reasoning effort for gpt-oss models, which otherwise spend most of it thinking."""
    p, extra = provider(), {}
    if p.get("tpm"):
        room = min(p["tpm"], rate_limiter.target()) - _prompt_tokens(system, user)
        if room < min(1024, max_tokens or 1024):
            raise ValueError("Request too large for Groq pacing budget")
        max_tokens = min(max_tokens or 1024, room, 2048)
    if max_tokens:
        extra["max_tokens"] = max_tokens
    if p.get("reasoning_effort") and "gpt-oss" in model:
        extra["reasoning_effort"] = p["reasoning_effort"]
    return extra


def _wait(err, attempt):
    """Seconds to wait after a rate limit: the server's retry-after if it gives one, else 20, 40, ..."""
    try:
        return min(90, max(1, int(float(err.response.headers.get("retry-after")))) + 1)
    except (AttributeError, TypeError, ValueError):
        return 20 * (attempt + 1)


def _groq_retry(error, attempt, window):
    """Extract only numeric quota fields, never the provider's raw message or IDs."""
    usage.record_groq(rate_limits=1)
    text = str(error)
    kind = re.search(r"\b(TPD|TPM|RPD|RPM)\b", text, re.I)
    limit_type = kind[1].upper() if kind else "unknown"
    fields = {key.lower(): int(value) for key, value in
              re.findall(r"\b(Limit|Used|Requested)[: ]+(\d+)", text, re.I)}
    headers = error.response.headers
    try:
        if "retry-after" in headers:
            delay = float(headers["retry-after"])
        else:
            delay = float(headers["retry-after-ms"]) / 1000
        if not math.isfinite(delay) or delay < 0:
            raise ValueError
    except (KeyError, ValueError):
        delay = 20 * (attempt + 1)
    wait_ms = max(100, math.ceil(delay * 1000))
    defer = limit_type in {"TPD", "RPD"} or wait_ms > 90_000 or attempt == 4
    if window.remaining_ms and window.remaining_ms() <= wait_ms + window.margin_ms:
        defer = True
    print(json.dumps({"event": "groq_rate_limit", "limit_type": limit_type, **fields,
                      "retry_after_seconds": delay, "action": "defer" if defer else "retry"}))
    if defer:
        pause = limit_type in {"TPD", "RPD"} or wait_ms > 90_000 or attempt == 4
        error_type = rate_limiter.QuotaPause if pause else rate_limiter.Deferred
        raise error_type(f"Groq rate limit ({limit_type})") from None
    window.wait(wait_ms)


def _complete(system, user, model, max_tokens=None, thinking=True):
    """(reply text, finish_reason) of one chat completion. Retries with waits on rate limits
    (new Kimi accounts allow only 3 requests/min; Groq's free tier ~8K tokens/min);
    raises RateLimited if it never gets through.
    thinking=False asks the model to answer without reasoning first: ~25x faster and far fewer
    tokens for simple judgments. A model that can't do that answers with reasoning instead."""
    extra = _options(model, system, user, max_tokens)
    if not thinking and provider().get("thinking_toggle") and model not in _always_thinks:
        extra["extra_body"] = {"thinking": {"type": "disabled"}}   # only providers that accept it (Kimi)
    window = rate_limiter.current.get() if name() == "Groq" else None
    for attempt in range(5):
        if window:
            ticket = window.reserve(_prompt_tokens(system, user) + extra["max_tokens"])
            extra["timeout"] = window.timeout()
        try:
            r = _llm().chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                **extra,
            )
            tokens = getattr(r, "usage", None)
            usage.record_llm_response(tokens)
            if window and tokens and tokens.prompt_tokens is not None and tokens.completion_tokens is not None:
                window.reconcile(ticket, tokens.prompt_tokens + tokens.completion_tokens)
            return (r.choices[0].message.content or "").strip(), r.choices[0].finish_reason
        except BadRequestError as e:
            if "extra_body" in extra and "thinking" in str(e):     # this model can't turn reasoning off:
                _always_thinks.add(model)                          # ask again with it on, and remember
                extra.pop("extra_body")
                print(f"  {model} can't answer without reasoning; using reasoning.")
                continue
            raise
        except RateLimitError as e:
            if window:
                window.reconcile(ticket, 0)
                _groq_retry(e, attempt, window)
                continue
            wait = _wait(e, attempt)
            print(f"  {name()} rate limit hit, waiting {wait}s...")
            time.sleep(wait)
    raise RateLimited(f"{name()} rate limit: gave up after 5 tries")


def ask(system, user, model, max_tokens=None, thinking=True):
    """One chat completion's reply text."""
    return _complete(system, user, model, max_tokens, thinking)[0]


def parse_json(text):
    """The JSON object in a reply, ignoring ``` fences or words around it. Raises ValueError."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in the reply")
    obj = json.loads(text[start:end + 1])          # JSONDecodeError is a ValueError
    if not isinstance(obj, dict):
        raise ValueError("the reply's JSON isn't an object")
    return obj


def ask_json(system, user, model, tries=2, max_tokens=32768, thinking=True):
    """A reply that is one JSON object (a dict). Asks again if the reply isn't valid JSON; raises
    ValueError if it never is (callers then fall back to smaller requests). max_tokens is generous
    because a thinking model's reasoning counts against it: too low and the answer is cut off or empty.
    (On Groq it's shrunk to fit the per-minute token budget.)"""
    err = None
    for attempt in range(tries):
        text, finish = _complete(system, user, model, max_tokens, thinking)
        try:
            if not text:
                raise ValueError(f"empty reply, finish_reason={finish}")
            return parse_json(text)
        except ValueError as e:
            cut = " (cut off: hit max_tokens)" if finish == "length" else ""
            err = f"{e}{cut}; reply began: {text[:150]!r}" if text else f"{e}{cut}"
            if attempt < tries - 1:
                print(f"  {name()}'s reply wasn't valid JSON ({err}); asking again...")
    raise ValueError(f"no valid JSON from {name()} ({err})")
