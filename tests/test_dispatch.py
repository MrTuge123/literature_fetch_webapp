"""The dispatch Lambda queues one FIFO message per subscriber, in one group, deduplicated per day."""
import json

import boto3
import pytest

from api import dispatch
from digest.dynamo_store import DynamoStore
from digest.prefs import Preferences
from tests.test_prefs import merged


@pytest.fixture
def queue(dynamo_table, monkeypatch):
    sqs = boto3.client("sqs", region_name="us-east-2")
    url = sqs.create_queue(QueueName="litfetch-jobs.fifo",
                           Attributes={"FifoQueue": "true"})["QueueUrl"]
    monkeypatch.setenv("LITFETCH_QUEUE_URL", url)
    return sqs, url


def add_users(*ids):
    ds = DynamoStore()
    for sid in ids:
        ds.save_preferences(Preferences.model_validate({**merged("subscribers/_template.yaml"), "id": sid}))


def received(sqs, url):
    out = []
    while True:
        r = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10,
                                MessageSystemAttributeNames=["MessageGroupId"])
        if not r.get("Messages"):
            return out
        for m in r["Messages"]:
            out.append((json.loads(m["Body"]), m["Attributes"]["MessageGroupId"]))
            sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])


def test_queues_one_job_per_subscriber_in_one_group(queue):
    sqs, url = queue
    add_users("b_lab", "a_lab")
    DynamoStore().add_seen("left_lab", {"x"})                # data but no PREFS: not a subscriber
    assert dispatch.handler({}, None) == {"queued": ["a_lab", "b_lab"]}
    msgs = received(sqs, url)
    assert sorted(m[0]["user"] for m in msgs) == ["a_lab", "b_lab"]
    assert {m[1] for m in msgs} == {"weekly-digest"}          # one group = one at a time
    assert all("dry_run" not in m[0] for m in msgs)           # the worker's default decides


def test_some_users_and_a_dry_run_flag(queue):
    sqs, url = queue
    add_users("a_lab", "b_lab", "c_lab")
    assert dispatch.handler({"users": ["c_lab"], "dry_run": True}, None) == {"queued": ["c_lab"]}
    assert received(sqs, url) == [({"user": "c_lab", "dry_run": True}, "weekly-digest")]


def test_unknown_users_are_refused(queue):
    add_users("a_lab")
    with pytest.raises(LookupError, match="nobody"):
        dispatch.handler({"users": ["a_lab", "nobody"]}, None)


def test_more_than_ten_users_and_no_duplicates_the_same_day(queue):
    sqs, url = queue
    add_users(*[f"lab{i:02d}" for i in range(23)])
    assert len(dispatch.handler({}, None)["queued"]) == 23
    dispatch.handler({}, None)                                # retried right away
    assert len(received(sqs, url)) == 23                      # FIFO deduplication dropped the repeats


def test_needs_the_queue_url(dynamo_table, monkeypatch):
    monkeypatch.delenv("LITFETCH_QUEUE_URL", raising=False)
    add_users("a_lab")
    with pytest.raises(RuntimeError, match="LITFETCH_QUEUE_URL"):
        dispatch.handler({}, None)


def test_dispatch_to_worker_round_trip(queue, monkeypatch):
    """What AWS does each Monday: dispatch queues jobs, SQS hands each one to the worker."""
    from api import worker
    from digest import env
    sqs, url = queue
    add_users("a_lab", "b_lab")
    runs = []
    monkeypatch.setattr(worker, "run_subscriber", lambda p, store, secrets, dry_run: runs.append((p.id, dry_run)) or [])
    monkeypatch.setattr(worker, "_store", None)
    monkeypatch.setattr(worker, "_secrets", None)
    previous = env.use(env.EnvSecrets())
    try:
        dispatch.handler({}, None)
        while True:                                               # like the event source: 1 message per run
            r = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=1)
            if not r.get("Messages"):
                break
            m = r["Messages"][0]
            out = worker.handler({"Records": [{"messageId": m["MessageId"], "body": m["Body"]}]}, None)
            assert out == {"batchItemFailures": []}
            sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])
    finally:
        env.use(previous)
    assert runs == [("a_lab", True), ("b_lab", True)]             # in order, dry runs until M9


@pytest.mark.parametrize("date,utc", [("2026-12-21", 12), ("2026-07-06", 11)])
def test_monday_open_and_hourly_checks(queue, date, utc):
    sqs, url = queue
    add_users("a", "b")
    def dispatch_at(hour):
        return dispatch.handler({"scheduled_time": f"{date}T{hour:02}:00:00Z"}, None)["queued"]
    assert dispatch_at(utc-1) == []
    assert dispatch_at(utc) == ["a", "b"]
    assert [body["week"] for body, _ in received(sqs, url)] == [date, date]
    add_users("c")
    assert dispatch_at(utc) == dispatch_at(utc+1) == []


def test_migration_and_deletion_without_scan(queue, monkeypatch):
    from digest import scheduling
    ds = DynamoStore()
    add_users("a", "b")
    ds.set_paused("b")
    for sid in ("a", "b"):
        ds.table.delete_item(Key={"PK": "SCHEDULE#ROSTER", "SK": sid})
    ds.backfill_roster()
    monkeypatch.setattr(ds.table, "scan", lambda **k: pytest.fail("unexpected full table scan"))
    assert scheduling.roster(ds) == ["a"]
    add_users("c")
    ds.set_paused("b", False)
    ds.delete_user("a")
    assert scheduling.roster(ds) == ["b", "c"]


def test_partial_send_retry_only_requeues_failed_user(queue, monkeypatch):
    sqs, url = queue
    add_users("a", "b")
    actual_send = sqs.send_message_batch
    monkeypatch.setattr(dispatch.boto3, "client", lambda *a, **kw: sqs)

    def partial(QueueUrl, Entries):
        response = actual_send(QueueUrl=QueueUrl, Entries=Entries[:1])
        response["Failed"] = [{"Id": "1", "Code": "Throttled"}]
        return response

    monkeypatch.setattr(sqs, "send_message_batch", partial)
    event = {"scheduled_time": "2026-12-21T12:00:00Z"}
    with pytest.raises(RuntimeError, match="could not queue: b"):
        dispatch.handler(event, None)
    monkeypatch.setattr(sqs, "send_message_batch", actual_send)
    assert dispatch.handler(event, None)["queued"] == ["b"]
    assert [body["user"] for body, group in received(sqs, url)] == ["a", "b"]


def test_priority_then_shortest_digest_including_resumes(queue):
    from datetime import datetime, timezone
    from digest.scheduling import ordered_roster
    ds = DynamoStore()
    add_users("big", "small", "new", "lab", "owner", "paused")
    ds.set_priority(["lab", "paused", "owner"])
    ds.set_paused("paused")
    for sid, tokens, status in [("big", 23000, "deferred"), ("big", 4000, "completed"),
                                ("small", 9000, "completed")]:
        ds.save_digest_usage(sid, {"started_at": datetime.now(timezone.utc).isoformat(),
                                   "week": "sample", "status": status,
                                   "input_tokens": tokens, "output_tokens": 0})
    assert ds.peak_digest_tokens("big") == 27000
    assert ordered_roster(ds) == ["lab", "owner", "small", "new", "big"]


def test_pause_drain_and_hourly_resume_in_order(queue, monkeypatch):
    from api import worker
    from digest import env, rate_limiter
    sqs, url = queue
    add_users("a", "b", "c")
    ds = DynamoStore()
    ds.set_priority(["b"])
    monkeypatch.setattr(worker, "_deps", lambda: (ds, env.EnvSecrets()))
    attempts = []

    def pipeline(prefs, store, secrets, dry_run, progress):
        attempts.append(prefs.id)
        if prefs.id == "a":
            if not progress:
                progress["papers"] = [{"title": "saved"}]
                raise rate_limiter.QuotaPause("TPD")
            assert progress["papers"] == [{"title": "saved"}]
        return []

    monkeypatch.setattr(worker, "run_subscriber", pipeline)
    def run(message):
        event = {"Records": [{"messageId": "msg", "body": json.dumps(message)}]}
        assert worker.handler(event, None) == {"batchItemFailures": []}

    def tick(hour):
        return dispatch.handler({"scheduled_time": f"2026-12-21T{hour}:00:00Z"}, None)["queued"]

    assert tick(12) == ["b", "a", "c"]
    first = received(sqs, url)
    for body, _ in first:
        run(body)
    assert attempts == ["b", "a"]
    assert tick(12) == []
    assert tick(13) == ["a", "c"]
    run(first[1][0])  # stale delivery from the exhausted round
    for body, _ in received(sqs, url):
        run(body)
        run(body)
    assert attempts == ["b", "a", "a", "c"]
    assert tick(14) == []
    assert dispatch.handler({"scheduled_time": "2026-12-22T06:00:00Z"}, None)["queued"] == []


def test_multiple_hourly_topups_finish_each_digest_once(queue, monkeypatch):
    """A single digest can cost more than any one hourly refill."""
    from datetime import datetime, timedelta, timezone
    from api import worker
    from digest import env, rate_limiter
    sqs, url = queue
    ds = DynamoStore()
    add_users("first", "second", "last")
    ds.set_priority(["first", "second"])
    monkeypatch.setattr(worker, "_deps", lambda: (ds, env.EnvSecrets()))
    target = {"first": 2500, "second": 21000, "last": 3000}
    completed, charged = [], []
    credit = 5000

    def pipeline(prefs, store, secrets, dry_run, progress):
        nonlocal credit
        remaining = target[prefs.id] - progress.get("used", 0)
        spent = min(credit, remaining)
        credit -= spent
        charged.append(spent)
        if spent < remaining:
            progress.update(papers=[{"title": "snapshot"}], used=target[prefs.id]-remaining+spent)
            raise rate_limiter.QuotaPause("TPD")
        completed.append(prefs.id)
        return []

    monkeypatch.setattr(worker, "run_subscriber", pipeline)
    monday = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
    counts = []
    for hour in range(5):
        if hour:
            credit += 8333
        event = {"scheduled_time": (monday+timedelta(hours=hour)).isoformat()}
        counts.append(len(dispatch.handler(event, None)["queued"]))
        for body, _ in received(sqs, url):
            result = worker.handler({"Records": [{"messageId": "m", "body": json.dumps(body)}]}, None)
            assert result == {"batchItemFailures": []}
    assert counts == [3, 2, 2, 2, 0]
    assert sum(charged) == sum(target.values())
    assert completed == ["first", "second", "last"]


def test_week_rollover_and_overnight_retry(queue):
    from digest.scheduling import Backlog, scheduled_time
    ds = DynamoStore()
    week, tick, opening = scheduled_time("2026-12-21T12:00:00Z")
    assert opening and week == "2026-12-21"
    backlog = Backlog(ds, week, False)
    backlog.open(["a", "b"])
    backlog.mark(["a"], tick, "waiting", pause=True)
    backlog.mark(["a", "b"], tick, "queued")  # receipt arrives after worker pause
    assert backlog.ready(backlog.read(), tick) == []
    for stamp in ["2026-12-22T06:00:00Z", "2026-12-28T11:00:00Z"]:
        same, later, opening = scheduled_time(stamp)
        assert same == week and not opening
        assert backlog.ready(backlog.read(), later) == ["a"]
    new, _, opening = scheduled_time("2026-12-28T12:00:00Z")
    assert opening and new == "2026-12-28"
    assert Backlog(ds, new, False).read() is None
    assert Backlog(ds, week, True).read() is None


def test_failed_checkpoint_does_not_acknowledge_sqs(queue, monkeypatch):
    from api import worker
    from digest import env, rate_limiter
    sqs, url = queue
    ds = DynamoStore()
    add_users("lab")
    monkeypatch.setattr(worker, "_deps", lambda: (ds, env.EnvSecrets()))

    def pause(*args, **kwargs):
        raise rate_limiter.QuotaPause("TPD")

    def unavailable(*args):
        raise RuntimeError("DynamoDB unavailable")

    monkeypatch.setattr(worker, "run_subscriber", pause)
    monkeypatch.setattr(worker.Checkpoint, "save", unavailable)
    dispatch.handler({"scheduled_time": "2026-12-21T12:00:00Z"}, None)
    body, _ = received(sqs, url)[0]
    event = {"Records": [{"messageId": "m", "body": json.dumps(body)}]}
    assert worker.handler(event, None) == {"batchItemFailures": [{"itemIdentifier": "m"}]}
    assert dispatch.handler({"scheduled_time": "2026-12-21T13:00:00Z"}, None)["queued"] == []
