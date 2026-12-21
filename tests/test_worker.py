"""The worker Lambda handler: finds the user's settings in DynamoDB, secrets in Parameter Store,
runs the pipeline, defaults to a dry run, and reports failures the way SQS expects."""
import json

import boto3
import pytest

from api import worker
from digest import env
from digest.dynamo_store import DynamoStore
from digest.sources import pubmed
from digest.ssm_secrets import ParameterStoreSecrets
from tests.test_pipeline import A, B, WEBHOOK, prefs, world  # noqa: F401  (world is a fixture)


@pytest.fixture
def lambda_env(dynamo_table, monkeypatch):
    """A table with user 'lab', its webhook in Parameter Store, and a fresh worker module state."""
    boto3.client("ssm", region_name="us-east-2").put_parameter(
        Name="/litfetch/SLACK_WEBHOOK_URL", Value=WEBHOOK, Type="SecureString")
    DynamoStore().save_preferences(prefs())
    monkeypatch.setattr(worker, "_store", None)
    monkeypatch.setattr(worker, "_secrets", None)
    previous = env.use(env.EnvSecrets())
    yield
    env.use(previous)


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(worker, "run_subscriber",
                        lambda p, store, secrets, dry_run: seen.append((p, store, secrets, dry_run)) or [])
    return seen


def test_direct_invoke_is_a_dry_run_by_default(lambda_env, calls):
    assert worker.handler({"user": "lab"}, None) == {"user": "lab", "dry_run": True, "failed": []}
    (p, store, secrets, dry), = calls
    assert p.id == "lab" and p.max_papers == 2
    assert isinstance(store, DynamoStore) and isinstance(secrets, ParameterStoreSecrets)
    assert env.get("SLACK_WEBHOOK_URL") == WEBHOOK            # every module now reads Parameter Store


def test_dry_run_can_be_turned_off(lambda_env, calls, monkeypatch):
    worker.handler({"user": "lab", "dry_run": False}, None)
    monkeypatch.setenv("LITFETCH_DRY_RUN_DEFAULT", "false")   # after the cut-over
    worker.handler({"user": "lab"}, None)
    assert [c[3] for c in calls] == [False, False]


def test_bad_jobs_raise_clear_errors(lambda_env, calls):
    with pytest.raises(ValueError, match="needs a user"):
        worker.handler({}, None)
    with pytest.raises(LookupError, match="nobody"):
        worker.handler({"user": "nobody"}, None)
    assert calls == []


def test_sqs_batch_reports_only_the_failed_messages(lambda_env, calls):
    event = {"Records": [{"messageId": "m1", "body": json.dumps({"user": "lab"})},
                         {"messageId": "m2", "body": json.dumps({"user": "nobody"})},
                         {"messageId": "m3", "body": "not json"}]}
    assert worker.handler(event, None) == {"batchItemFailures": [{"itemIdentifier": "m2"},
                                                                 {"itemIdentifier": "m3"}]}
    assert len(calls) == 1


def test_end_to_end_with_the_real_pipeline(lambda_env, world):
    """Nothing mocked between the handler and the pipeline: webhook from SSM, state in DynamoDB."""
    result = worker.handler({"user": "lab", "dry_run": False}, None)
    assert result == {"user": "lab", "dry_run": False, "failed": []}
    (url, text), = world["slack"]
    assert url == WEBHOOK and A["title"] in text
    from digest import paper
    assert DynamoStore().load_seen("lab") == paper.ids(A) | paper.ids(B)


def test_usage_tracks_sqs_age_and_calls_in_source_threads(lambda_env, monkeypatch, capsys):
    class EmptyPubMed:
        def raise_for_status(self):
            pass

        def json(self):
            return {"esearchresult": {"idlist": []}}

    monkeypatch.setattr(pubmed.requests, "get", lambda *args, **kwargs: EmptyPubMed())
    event = {"Records": [{"messageId": "m1", "body": json.dumps({"user": "lab", "dry_run": False}),
                          "attributes": {"SentTimestamp": "1"}}]}
    assert worker.handler(event, None) == {"batchItemFailures": []}
    worker.handler({"user": "lab"}, None)

    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()
            if line.startswith('{"event": "digest_usage"')]
    queued, direct = logs
    assert queued["queue_age_ms"] > 0 and direct["queue_age_ms"] is None
    assert queued["duration_ms"] >= 0
    assert queued["input_tokens"] == queued["output_tokens"] == 0
    assert queued["api_calls"]["pubmed"] == direct["api_calls"]["pubmed"] == 1
    assert queued["api_calls"]["dynamodb"] >= 1
    assert queued["api_calls"]["ssm"] == 1 and "ssm" not in direct["api_calls"]
    (item,) = DynamoStore()._query("lab", "DIGEST#")
    assert item["usage"] == {k: v for k, v in queued.items() if k not in ("event", "user")}
    assert item["ttl"] > 0


def test_persists_failed_attempt_without_suppressing_sqs_retry(lambda_env, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("source unavailable")

    monkeypatch.setattr(worker, "run_subscriber", fail)
    job = json.dumps({"user": "lab", "dry_run": False})
    event = {"Records": [{"messageId": "m1", "body": job}]}
    expected = {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert worker.handler(event, None) == expected
    assert worker.handler(event, None) == expected
    items = DynamoStore()._query("lab", "DIGEST#")
    assert [item["usage"]["status"] for item in items] == ["error", "error"]


def test_quota_deferral_persists_partial_usage_and_retries(lambda_env, monkeypatch):
    from types import SimpleNamespace
    from digest import rate_limiter, usage

    def fail(*args, **kwargs):
        usage.record_llm_response(SimpleNamespace(prompt_tokens=600, completion_tokens=50))
        rate_limiter.current.get().wait(60000)

    monkeypatch.setattr(worker, "run_subscriber", fail)
    job = json.dumps({"user": "lab", "dry_run": False, "slot": 7})
    context = SimpleNamespace(get_remaining_time_in_millis=lambda: 35000)
    out = worker.handler({"Records": [{"messageId": "m", "body": job}]}, context)
    assert out == {"batchItemFailures": [{"itemIdentifier": "m"}]}
    report = DynamoStore()._query("lab", "DIGEST#")[0]["usage"]
    assert report["status"] == "deferred" and report["slot"] == 7
    assert report["input_tokens"] == 600 and report["remaining_ms"] == 35000


def test_finished_week_is_not_delivered_again(lambda_env, calls):
    job = {"user": "lab", "dry_run": False, "week": "2026-12-21"}
    worker.handler(job, None)
    worker.handler(job, None)
    assert len(calls) == 1
