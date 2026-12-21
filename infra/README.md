# infra/ — AWS CDK app (Python)

```bash
cd infra
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cdk synth                              # build the templates (and the Lambda zip) locally, no AWS calls
cdk diff   --profile litfetch          # what a deploy would change
cdk deploy --all --profile litfetch    # create / update every stack
```

Or from the repo root, tests + website build + deploy in one go: `scripts/deploy.sh`.

Deploy the website (build first: the stack copies `web/dist`):

```bash
cd web && npm run build && cd ../infra
cdk deploy LitFetchWeb LitFetchApi --profile litfetch   # the API's CORS follows the site's address
```

Options for the backend stack:

| How | What |
| --- | --- |
| `~/.cdk.json`: `{"context": {"alertEmail": "you@umich.edu"}}` | alarm emails go there (required; `LITFETCH_ALERT_EMAIL=...` also works, `none` for no emails) |
| `cdk.json` → `"schedule": "on"/"off"` | the Monday schedule (committed, so every deploy keeps it) |
| `cdk.json` → `"email": "smtp"/"ses"` | how email is sent: the Gmail account's SMTP login (`SMTP_*` in Parameter Store), or SES (`SES_FROM`) |
| `cdk.json` → `"dryRun": "on"/"off"` | on = jobs only log what they'd send; off = really send (docs/CUTOVER.md) |
| `cdk deploy -c localDev=off ...` | stop allowing the local dev server (`http://localhost:5173`) to call the API; the CloudFront site is always allowed |
| `cdk deploy -c webOrigins=https://a.example ...` | extra sites allowed to call the API from a browser |

| Stack | Contents |
| --- | --- |
| `LitFetchData` | DynamoDB table `LitFetch` (PK/SK, provisioned 10/10, TTL on `ttl`, retained on delete, deletion protection on) |
| `LitFetchApi` | Cognito user pool `litfetch-users` (email login, invite-only via `litfetch-presignup`, group `admins`, Lite plan, retained), app client `litfetch-web`, HTTP API `litfetch-api` (JWT check on every route but `/health`, 10 req/s) → Lambda `litfetch-api-fn` (`api/http.py`) |
| `LitFetchWeb` | Private S3 bucket (Block Public Access, HTTPS only) holding `web/dist`, read only by CloudFront distribution (Origin Access Control). HTTPS, security headers, price class 100, unknown paths → `index.html` (SPA routing). `assets/` cached a year, `index.html` never cached and invalidated on deploy. Outputs `WebUrl`. |
| `LitFetchBackend` | `litfetch-weekly` schedule (Monday 7 AM New York start, hourly recovery) → `litfetch-dispatch` Lambda → `litfetch-jobs.fifo` queue (failed twice → `litfetch-jobs-failed.fifo`) → `litfetch-worker` Lambda (one user at a time). `litfetch-alerts` SNS topic + 3 alarms (failed job, dispatch error, posting failed). |

### Monday backlog and Groq pacing

The existing EventBridge schedule checks hourly. The Monday 7 AM New York
invocation opens the weekly roster. The hour is `context.digestStartHour`
in `infra/cdk.json`. The original scheduled timestamp determines the local
Monday and UTC hour number (`tick`), even for delayed events. An idle
invocation reads the current backlog and returns without sending a job.
Checks continue after midnight. A new week begins the following Monday at 7.

Dispatch queues the entire active roster in one FIFO group. Priority IDs come
first in the configured order. Remaining users are ordered by their smallest
estimated workload first. The estimate is the largest completed weekly token
total in the past 30 days, including partial attempts. Unknown demand defaults
to 25,000 tokens. New accounts enter next Monday. The worker checks for pauses
and deletions again before it runs each job.

The worker shares a rolling 60-second token window with API previews in
`RATE#GROQ`. Each call reserves estimated prompt tokens and a capped output
allowance, then replaces the estimate with reported usage. The target is
`context.groqTargetTPM` (7,000). Other applications and estimation errors
can still cause provider limits. The worker follows Groq's actual responses
instead of assuming a fixed hourly refill.

- **Quota pause.** A daily limit, long delay or exhausted rate-limit retries
  pauses the round. The worker checkpoints completed work, marks the job
  waiting and acknowledges the SQS message. Later jobs from that round drain
  without calling Groq. At the next top of the hour, dispatch queues waiting
  jobs in the same order. If only Lambda time is low, the worker defers that
  subscriber and lets other jobs continue.
- **Resume.** A snapshot includes enriched candidates, partial relevance
  scores, completed summaries and translations. A changed settings fingerprint
  invalidates the snapshot. If quota ran out before the search completed,
  the next attempt starts the search anew. Snapshot chunks under
  `USER#… / RESUME#…` expire after eight days. Weekly state under
  `SCHEDULE#<Monday>` expires after 14 days. Live and preview data are separate.
- **Errors.** Infrastructure errors, failed checkpoint writes and unhandled
  exceptions still use the existing SQS policy (90-minute visibility, two
  receives, then DLQ). They can block the FIFO group. A hard timeout can lose
  progress since the last checkpoint. A delivery failure still triggers the
  existing posting alarm. Check each destination before manual recovery.
  Neither SMTP nor Slack delivery is atomic with a DynamoDB receipt.
- **Manual invocation.** An empty dispatch event still selects everyone.
  Use `{"users":["example"],"dry_run":true}` for a targeted preview. Manual
  jobs bypass automated weekly recovery. Scheduled dry runs can write
  scheduling, pacing and temporary checkpoint metadata, without sending
  digests or recording seen papers.

#### Rollout from the repository root

1. Put the ordered priority IDs in a git-ignored `digest-priority.local` JSON
   array, for example `["lab-id","owner-id"]`. Without saved priority,
   all subscribers are ordered by estimated size.
2. Run `python3.12 -m scripts.digest_roster --priority digest-priority.local`
   to preview the order. This is read-only and may take several minutes before
   the roster index is ready. The script uses profile `litfetch` in `us-east-2`.
3. Between weekly runs, deploy the API and backend with `scripts/deploy.sh`.
   Then run `python3.12 -m scripts.digest_roster --priority digest-priority.local --apply`
   to backfill the roster and save priority before the next Monday. No digests
   are queued by this command. The API maintains roster pointers when settings
   change. Until the backfill completes, Monday discovery uses a paced scan.
4. Check `/aws/lambda/litfetch-dispatch` for the queued order and
   `/aws/lambda/litfetch-worker` for `digest_paused`, `groq_rate_limit`
   and `digest_usage`. A deferred attempt should resume at a later tick.
   A completed subscriber should have one completion per live week. Check
   genuine failures in the failed queue. Disabling the schedule stops new
   checks but does not cancel messages already queued.

No new AWS resources. The scheduler and dispatch Lambda run about 168 times
per week, including inexpensive idle reads. Checkpoints add temporary storage
and reads/writes on the existing provisioned table. Lambda pacing waits and
extra logs can increase billable usage. Quota pauses do not keep a Lambda
running between hours.

### Digest usage

The worker records one `digest_usage` event per attempt in `/aws/lambda/litfetch-worker` and saves
the same measurements in the existing DynamoDB table for 90 days. Dry runs log usage without writing
to DynamoDB. `queue_age_ms` is time since SQS accepted the message, including any prior retry delay.
Direct invocations leave it blank. Reported tokens come from successful LLM responses. Request counts
include attempted calls, even when a provider rejects or fails a request.

In CloudWatch Logs Insights, select the worker log group and run:

```sql
fields @timestamp, user, week, tick, duration_ms, queue_age_ms, input_tokens, output_tokens,
       groq_wait_ms, groq_rate_limits, remaining_ms,
       api_calls.groq, api_calls.pubmed, api_calls.openalex, status
| filter event = "digest_usage"
| sort @timestamp desc
```

**Email (SES):** both Lambdas send email through Amazon SES (`litfetch_infra/ses.py`), from the
address in Parameter Store `/litfetch/SES_FROM`, which must be verified in SES (us-east-2):

```bash
aws sesv2 create-email-identity --email-identity you@umich.edu --profile litfetch --region us-east-2
python scripts/put_secrets.py --profile litfetch --set SES_FROM      # type the same address
```

While SES is in its sandbox, recipients must be verified too (200 emails a day). Locally and in
GitHub Actions, email still goes over SMTP (`SMTP_*` in `.env`).

Region is always `us-east-2` (see `app.py`). Both Lambdas share one zip, built without Docker:
`litfetch_infra/bundling.py` runs `pip install --platform manylinux2014_aarch64` and copies
`digest/`, `api/` and `config.yaml` (never `.env`, `seen/`, `history/` or `subscribers/`).
