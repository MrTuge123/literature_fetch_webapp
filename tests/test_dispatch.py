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
def test_scheduled_slots_and_durable_retry(queue, date, utc):
    sqs, url = queue
    ds = DynamoStore()
    ids = [f"lab{i}" for i in range(6)]
    add_users(*ids)
    for i, sid in enumerate(ids):
        ds.assign_slot(sid, 7 + i)
    for i, sid in enumerate(ids):
        event = {"scheduled_time": f"{date}T{utc+i}:00:00Z"}
        assert dispatch.handler(event, None)["queued"] == [sid]
        assert received(sqs, url)[0][0] == {"user": sid, "week": date, "slot": 7+i}
        assert dispatch.handler(event, None)["queued"] == []


def test_balance_preview_stability_pause_and_signup(queue, monkeypatch):
    from digest import scheduling
    ds = DynamoStore()
    add_users("a", "b", "c", "d")
    ds.set_paused("d")
    monkeypatch.setattr(ds, "peak_digest_tokens", lambda sid: {"a": 60000, "b": 15000}.get(sid))
    result, loads = scheduling.plan(ds, (7, 8), initial={"b": 8})
    assert result == {"a": 7, "b": 8, "c": 8}
    assert loads == {7: 60000, 8: 40000}
    assert ds.digest_slots() == dict.fromkeys("abcd")
    scheduling.plan(ds, (7, 8), initial={"b": 8}, apply=True)
    ds.set_paused("d", False)
    assert scheduling.plan(ds, (7, 8), apply=True)[0] == result | {"d": 8}
    ds.set_paused("b")
    assert scheduling.scheduled_users(ds, 8) == ["c", "d"]
    ds.delete_user("d")
    assert "d" not in ds.digest_slots()


def test_migration_preserves_paused_and_future_signups_without_scan(queue, monkeypatch):
    from digest import scheduling
    ds = DynamoStore()
    add_users("a", "b")
    ds.set_paused("b")
    for sid in ("a", "b"):  # legacy preferences predate roster pointers
        ds.table.delete_item(Key={"PK": "SCHEDULE#SLOTS", "SK": sid})
    ds.backfill_roster()
    monkeypatch.setattr(ds.table, "scan", lambda **k: pytest.fail("unexpected full table scan"))
    ds.backfill_roster()
    assert scheduling.plan(ds, (7, 8), apply=True)[0] == {"a": 7}
    add_users("a", "c")
    ds.set_paused("b", False)
    assert scheduling.plan(ds, (7, 8), apply=True)[0] == {"a": 7, "b": 8, "c": 7}


def test_capacity_accounts_for_hourly_refill_and_no_unused_credit():
    from digest.scheduling import projected_balance
    assert projected_balance({7: 0, 12: 200000}) == 0
    assert projected_balance({7: 120000, 8: 90000}) < 0
    assert projected_balance({7: 120000, 12: 90000}, 10) == 10666


def test_partial_send_retry_only_requeues_failed_user(queue, monkeypatch):
    sqs, url = queue
    add_users("a", "b")
    for sid in ("a", "b"):
        DynamoStore().assign_slot(sid, 8)
    actual_send = sqs.send_message_batch
    monkeypatch.setattr(dispatch.boto3, "client", lambda *a, **kw: sqs)

    def partial(QueueUrl, Entries):
        response = actual_send(QueueUrl=QueueUrl, Entries=Entries[:1])
        response["Failed"] = [{"Id": "1", "Code": "Throttled"}]
        return response

    monkeypatch.setattr(sqs, "send_message_batch", partial)
    event = {"scheduled_time": "2026-12-21T13:00:00Z"}
    with pytest.raises(RuntimeError, match="could not queue: b"):
        dispatch.handler(event, None)
    monkeypatch.setattr(sqs, "send_message_batch", actual_send)
    assert dispatch.handler(event, None)["queued"] == ["b"]
    assert [body["user"] for body, group in received(sqs, url)] == ["a", "b"]


def test_overflow_only_for_growth_and_stays_stable(monkeypatch):
    from digest import scheduling
    regular = list(range(7, 13))
    mapped = dict(zip("abcdef", regular))
    weights = dict.fromkeys(mapped, 38000)
    initial, loads = scheduling.allocate(weights, regular, mapped, 13)
    assert initial == mapped and 13 not in loads
    weights["g"] = 25000
    expanded, loads = scheduling.allocate(weights, regular, mapped, 13)
    assert expanded == mapped | {"g": 13}
    assert scheduling.projected_balance(loads) == -3000
    assert scheduling.allocate(dict.fromkeys(expanded, 1000), regular, expanded, 13)[0] == expanded
    monkeypatch.setenv("LITFETCH_OVERFLOW_HOUR", "13")
    assert scheduling.scheduled_time("2026-12-21T18:00:00Z") == ("2026-12-21", 13)
