"""Worker Lambda: one subscriber's digest per job.

    {"user": "wang_lab"}                     run it (dry run unless told otherwise, see below)
    {"user": "wang_lab", "dry_run": false}   really post and save
    an SQS event whose message bodies are those JSON objects (M4: the weekly queue)

dry_run defaults to true until the M9 cut-over, because the old slack_post repo still sends the
real digest; set the function's LITFETCH_DRY_RUN_DEFAULT=false then. A dry run prints the
messages to the logs without saving paper history. Scheduled previews keep temporary progress.

Settings come from the subscriber's PREFS item, seen papers and history from DynamoDB, API keys
and webhook URLs from Parameter Store (/litfetch/<NAME>)."""
import json
import os
import traceback

from botocore.exceptions import BotoCoreError, ClientError

from digest import env, rate_limiter, usage
from digest.scheduling import Backlog
from digest.pipeline import run_subscriber
from digest.checkpoint import Checkpoint

_store = _secrets = None          # created on the first job, then reused while the Lambda is warm


def _deps():
    global _store, _secrets
    if _store is None:
        from digest.dynamo_store import DynamoStore
        from digest.ssm_secrets import ParameterStoreSecrets
        _store, _secrets = DynamoStore(), ParameterStoreSecrets()
        env.use(_secrets)
    return _store, _secrets


def _dry_run(job):
    if "dry_run" in job:
        return bool(job["dry_run"])
    return os.getenv("LITFETCH_DRY_RUN_DEFAULT", "true").lower() != "false"


def run_job(job, sent_timestamp=None, context=None):
    """One subscriber's digest. Returns {"user", "dry_run", "failed": [chats that failed]}."""
    user = job.get("user") if isinstance(job, dict) else None
    if not user:
        raise ValueError('a job needs a user, e.g. {"user": "wang_lab"}')
    dry = _dry_run(job)
    status, prefs = "error", None
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    with usage.capture() as measurement:
        try:
            store, secrets = _deps()
            # FIFO serializes scheduled jobs. Cover a redispatch after SQS accepted
            # a send but dispatch died before writing its receipt.
            week = job.get("week")
            tick = job.get("tick")
            backlog = Backlog(store, week, dry) if week and tick is not None else None
            if backlog:
                reason = backlog.skip_reason(store, user, tick)
                if reason:
                    status = reason
                    return {"user": user, "dry_run": dry, "failed": [], "status": reason}
            if week and not dry and store.weekly_marker(user, week, "finished"):
                if backlog:
                    backlog.mark([user], tick, "done")
                status = "duplicate"
                return {"user": user, "dry_run": dry, "failed": []}
            prefs = store.load_preferences(user)
            if prefs is None:
                raise LookupError(f"no settings (PREFS item) for user {user!r}")
            checkpoint = Checkpoint(store.table, prefs, week, dry) if backlog else None
            progress = checkpoint.load() if checkpoint else None
            with rate_limiter.shared(store.table, remaining, margin_ms=60_000 if checkpoint else 20_000):
                try:
                    kwargs = {"progress": progress} if checkpoint else {}
                    failed = run_subscriber(prefs, store, secrets, dry_run=dry, **kwargs)
                except rate_limiter.Deferred as exc:
                    if not backlog:
                        raise
                    # Only acknowledge after both the snapshot and scheduling state
                    # are durable. A failed write is a real SQS failure.
                    checkpoint.save(progress)
                    pause = isinstance(exc, rate_limiter.QuotaPause)
                    backlog.mark([user], tick, "waiting", pause=pause)
                    status = "deferred"
                    print(json.dumps({"event": "digest_paused", "week": week, "tick": tick,
                                      "scope": "round" if pause else "subscriber"}))
                    return {"user": user, "dry_run": dry, "failed": [], "status": status}
            if week and not dry:
                try:
                    store.weekly_marker(user, week, "finished", save=True)
                except (BotoCoreError, ClientError):
                    print("Warning: unable to save delivery receipt after posting")
            if backlog:
                backlog.mark([user], tick, "done")
            status = "delivery_failed" if failed else "completed"
            if failed:
                print(f"Warning: {user}: posting failed for {', '.join(failed)}")
            return {"user": user, "dry_run": dry, "failed": failed}
        except rate_limiter.Deferred:
            status = "deferred"
            raise
        finally:
            report = {**measurement.snapshot(sent_timestamp), "status": status, "dry_run": dry}
            report["week"] = job.get("week")
            report["tick"] = job.get("tick")
            if "slot" in job:  # older messages still in flight
                report["slot"] = job["slot"]
            report["remaining_ms"] = remaining() if remaining else None
            if prefs is not None:
                report["model"] = prefs.model
            print(json.dumps({"event": "digest_usage", "user": user, **report}))
            if prefs is not None and not dry:
                try:
                    store.save_digest_usage(user, report)
                except (BotoCoreError, ClientError) as error:
                    # CloudWatch has the report. Don't retry a delivery over a failed metrics write.
                    print(f"Warning: digest usage could not be saved ({type(error).__name__})")


def handler(event, context):
    if isinstance(event, dict) and "Records" in event:        # SQS: report each failed message
        failures = []
        for record in event["Records"]:
            try:
                run_job(json.loads(record["body"]), record.get("attributes", {}).get("SentTimestamp"), context)
            except Exception:
                traceback.print_exc()
                failures.append({"itemIdentifier": record["messageId"]})
        return {"batchItemFailures": failures}
    return run_job(event, context=context)
