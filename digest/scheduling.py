"""One durable, ordered roster per Monday. SQS owns genuine failures."""
import datetime as dt
import os
import time
from zoneinfo import ZoneInfo

from boto3.dynamodb.conditions import Attr

EASTERN = ZoneInfo("America/New_York")


def scheduled_time(timestamp):
    when = dt.datetime.fromisoformat(timestamp)
    if when.tzinfo is None:
        raise ValueError("scheduled_time needs a timezone")
    local = when.astimezone(EASTERN)
    start = int(os.getenv("LITFETCH_START_HOUR", "7"))
    monday = local.date() - dt.timedelta(days=local.weekday())
    if local.weekday() == 0 and local.hour < start:
        monday -= dt.timedelta(days=7)
    return monday.isoformat(), int(when.timestamp()) // 3600, local.weekday() == 0 and local.hour == start


class Backlog:
    """Conditional writes keep dispatch receipts from overwriting faster workers."""
    def __init__(self, store, week, dry):
        self.table = store.table
        self.key = {"PK": f"SCHEDULE#{week}", "SK": "preview" if dry else "live"}

    def read(self):
        return self.table.get_item(Key=self.key, ConsistentRead=True).get("Item")

    def open(self, users):
        row = {**self.key, "order": users, "jobs": {}, "ttl": int(time.time()) + 14 * 86400}
        try:
            self.table.put_item(Item=row, ConditionExpression=Attr("PK").not_exists())
            return row
        except self.table.meta.client.exceptions.ConditionalCheckFailedException:
            return self.read()

    def change(self, edit):
        while True:
            row = self.read()
            if not row or not edit(row):
                return
            version = row.get("version", 0)
            row["version"] = version + 1
            condition = Attr("version").eq(version) if version else Attr("version").not_exists()
            try:
                self.table.put_item(Item=row, ConditionExpression=condition)
                return
            except self.table.meta.client.exceptions.ConditionalCheckFailedException:
                continue

    @staticmethod
    def ready(row, tick):
        if not row or tick <= row.get("paused", -1):
            return []
        return [sid for sid in row["order"] if sid not in row["jobs"] or
                (row["jobs"][sid]["state"] == "waiting" and row["jobs"][sid]["tick"] < tick)]

    def skip_reason(self, store, sid, tick):
        row = self.read()
        if not row or sid not in row["order"]:
            return "expired"
        prev = row["jobs"].get(sid)
        if prev and (prev["state"] == "done" or prev["tick"] > tick
                     or (prev["state"] == "waiting" and prev["tick"] == tick)):
            return "duplicate"
        if tick <= row.get("paused", -1):
            # Drain the FIFO group without starting searches or using SQS retries.
            self.mark([sid], tick, "waiting")
            return "waiting"
        if not store.active(sid):
            self.mark([sid], tick, "done")
            return "inactive"
        return None

    def mark(self, users, tick, state, *, pause=False):
        def edit(row):
            changed = False
            for sid in users:
                prev = row["jobs"].get(sid)
                if prev and (prev["tick"] > tick or prev["state"] == "done"
                             or (prev["tick"] == tick and state == "queued")):
                    continue
                row["jobs"][sid] = {"state": state, "tick": tick}
                changed = True
            if changed and pause:
                row["paused"] = max(tick, row.get("paused", -1))
            return changed
        self.change(edit)


def roster(store):
    if store.roster_ready():
        return [sid for sid in store.roster() if store.active(sid)]
    return store.list_subscribers(paced=True)


def ordered_roster(store, priority=None):
    """Freeze the order at opening. Ties are deterministic across retries."""
    priority = store.priority() if priority is None else priority
    users = set(roster(store))
    first = [sid for sid in priority if sid in users]
    rest = users.difference(first)
    return first + sorted(rest, key=lambda sid: (store.peak_digest_tokens(sid) or 25_000, sid))
