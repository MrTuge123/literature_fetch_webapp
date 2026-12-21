"""No real sleeps or network calls."""
from types import SimpleNamespace

import pytest

from digest import llm, rate_limiter as limiter


@pytest.fixture
def clock(monkeypatch):
    waits = []
    def sleep(seconds):
        waits.append(seconds)
    monkeypatch.setattr(limiter, "time", SimpleNamespace(time=lambda: 1000 + sum(waits), sleep=sleep))
    return waits


def test_cold_start_reconciles_and_waits_for_oldest(dynamo_table, clock):
    first = limiter.Window(dynamo_table)
    ticket = first.reserve(5000)
    first.reconcile(ticket, 3000)
    clock.append(10)
    limiter.Window(dynamo_table).reserve(2500)
    clock.append(10)
    limiter.Window(dynamo_table).reserve(2000)
    assert clock == [10, 10, 40]


def test_conflicting_reservation_is_retried(dynamo_table, clock, monkeypatch):
    window = limiter.Window(dynamo_table)
    replace = window._replace
    def race(previous, entries, now):
        monkeypatch.setattr(window, "_replace", replace)
        limiter.Window(dynamo_table).reserve(6000)
        return replace(previous, entries, now)
    monkeypatch.setattr(window, "_replace", race)
    window.reserve(1200)
    assert clock == [60]


def test_oversized_or_no_time(clock):
    window = limiter.Window(remaining_ms=lambda: 40000)
    with pytest.raises(ValueError, match="too large"):
        window.reserve(7001)
    window.reserve(7000)
    with pytest.raises(limiter.Deferred):
        window.reserve(1)
    assert clock == []


def test_groq_options_leave_room_for_output(monkeypatch):
    monkeypatch.setattr(llm, "_provider", llm.PROVIDERS["groq"])
    assert llm._options("model", "", "x"*20000, 32768)["max_tokens"] == 1185
    with pytest.raises(ValueError, match="Request too large"):
        llm._options("model", "", "x"*24000, 32768)
