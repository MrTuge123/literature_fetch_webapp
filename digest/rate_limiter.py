"""Groq rolling 60-second token reservations. One shared row for AWS callers."""
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

from boto3.dynamodb.conditions import Attr

from digest import usage

WINDOW_MS = 60_000
KEY = {"PK": "RATE#GROQ", "SK": "WINDOW"}


class Deferred(RuntimeError):
    """Must escape the pipeline's per-paper fallbacks and reach the job boundary."""


class QuotaPause(Deferred):
    """Groq has no capacity for the rest of the current hourly round."""


def target():
    return int(os.getenv("LITFETCH_GROQ_TPM", "7000"))


class Window:
    def __init__(self, table=None, remaining_ms=None, margin_ms=20_000):
        self.table = table
        self.remaining_ms = remaining_ms
        self.margin_ms = margin_ms
        self.local = {}

    def timeout(self):
        self.check()
        if self.remaining_ms:
            return min(60, (self.remaining_ms() - self.margin_ms) / 1000)
        return 60

    def check(self, delay_ms=0):
        if self.remaining_ms and self.remaining_ms() <= delay_ms + self.margin_ms:
            raise Deferred("Insufficient invocation time for Groq")

    def wait(self, delay_ms):
        self.check(delay_ms)
        time.sleep(delay_ms / 1000)
        usage.record_groq(wait_ms=delay_ms)

    def _read(self):
        if self.table is None:
            return self.local
        return self.table.get_item(Key=KEY, ConsistentRead=True).get("Item", {})

    def _replace(self, previous, entries, now):
        # Versioned writes prevent a simultaneous API preview or cold start
        # from spending the same free capacity.
        row = {**KEY, "entries": entries, "version": uuid4().hex, "ttl": now // 1000 + 300}
        if self.table is None:
            self.local = row
            return True
        condition = Attr("version").eq(previous["version"]) if previous else Attr("PK").not_exists()
        try:
            self.table.put_item(Item=row, ConditionExpression=condition)
            return True
        except self.table.meta.client.exceptions.ConditionalCheckFailedException:
            return False

    def reserve(self, tokens):
        if tokens > target():
            raise ValueError("Request too large for Groq pacing budget")
        ticket = uuid4().hex
        while True:
            self.check()
            previous = self._read()
            now = int(time.time() * 1000)
            entries = [e for e in previous.get("entries", []) if e[0] > now - WINDOW_MS]
            if sum(e[1] for e in entries) + tokens > target():
                self.wait(int(min(e[0] for e in entries)) + WINDOW_MS - now)
                continue
            if self._replace(previous, entries + [[now, tokens, ticket]], now):
                return ticket

    def reconcile(self, ticket, actual):
        # Keep the estimate if a response lacks usage. Age charges from request start.
        while True:
            previous = self._read()
            entries = previous.get("entries", [])
            match = next((e for e in entries if e[2] == ticket), None)
            if not match:
                return
            match[1] = actual
            if self._replace(previous, entries, int(time.time() * 1000)):
                return


current = ContextVar("groq_window", default=Window())


@contextmanager
def shared(table, remaining_ms=None, margin_ms=20_000):
    token = current.set(Window(table, remaining_ms, margin_ms))
    try:
        yield
    finally:
        current.reset(token)
