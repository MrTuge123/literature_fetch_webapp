"""Measure the external requests and provider-reported tokens for one digest job."""
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from threading import Lock

_active = ContextVar("digest_usage", default=None)


class Usage:
    def __init__(self):
        self.started_at = datetime.now(timezone.utc)
        self._start = time.monotonic()
        self._calls = Counter()
        self._lock = Lock()  # literature sources run in parallel
        self.groq_wait_ms = self.groq_rate_limits = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.llm_responses_without_usage = 0

    def snapshot(self, sent_timestamp):
        try:
            queue_age_ms = max(0, int(self.started_at.timestamp() * 1000) - int(sent_timestamp))
        except (TypeError, ValueError):
            queue_age_ms = None  # direct invocation or an event without SQS attributes
        return {
            "started_at": self.started_at.isoformat(timespec="microseconds"),
            "queue_age_ms": queue_age_ms,
            "duration_ms": round((time.monotonic() - self._start) * 1000),
            "api_calls": dict(self._calls),
            "groq_wait_ms": self.groq_wait_ms,
            "groq_rate_limits": self.groq_rate_limits,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "llm_responses_without_usage": self.llm_responses_without_usage,
        }

    def record_call(self, service):
        with self._lock:
            self._calls[service] += 1


@contextmanager
def capture():
    usage = Usage()
    token = _active.set(usage)
    try:
        yield usage
    finally:
        _active.reset(token)


def record_call(service):
    usage = _active.get()
    if usage is not None:
        usage.record_call(service)


def count_boto_calls(client, service):
    client.meta.events.register(f"before-send.{service}", lambda **_: record_call(service))


def record_llm_response(tokens):
    usage = _active.get()
    if usage is None:
        return
    input_tokens = getattr(tokens, "prompt_tokens", None)
    output_tokens = getattr(tokens, "completion_tokens", None)
    if input_tokens is None or output_tokens is None:
        usage.llm_responses_without_usage += 1
    usage.input_tokens += input_tokens or 0
    usage.output_tokens += output_tokens or 0
    details = getattr(tokens, "prompt_tokens_details", None)
    usage.cached_input_tokens += getattr(details, "cached_tokens", None) or 0


def record_groq(*, wait_ms=0, rate_limits=0):
    usage = _active.get()
    if usage is not None:
        usage.groq_wait_ms += wait_ms
        usage.groq_rate_limits += rate_limits
