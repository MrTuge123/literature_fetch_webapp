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
| `LitFetchBackend` | `litfetch-weekly` schedule (Mon 7 AM through noon New York) → `litfetch-dispatch` Lambda → `litfetch-jobs.fifo` queue (failed twice → `litfetch-jobs-failed.fifo`) → `litfetch-worker` Lambda (one user at a time). `litfetch-alerts` SNS topic + 3 alarms (failed job, dispatch error, posting failed). |

### Monday scheduling and Groq pacing

One EventBridge schedule invokes dispatch at each New York hour in
`infra/cdk.json` → `context.digestHours` plus an overflow check at `overflowHour`.
The six regular hours run from 7 through noon. The 1 PM check queues nothing
unless someone has been assigned there.
These are queue times. The FIFO group still runs one subscriber at a time. A failed
message can hold up later slots for the remainder of its 90-minute visibility timeout.
After two receives the queue moves the failed job to the DLQ.

Dispatch uses the original scheduled timestamp even if invocation is delayed. Each
accepted scheduled job gets a weekly DynamoDB receipt. The worker checks a second
receipt for completed scheduled jobs. Both expire after 21 days. SQS deduplication
covers short retries while dispatch saves receipts. Delivery and the receipt write
are separate operations, so check Slack and email before manual recovery.
Manual `{}` still selects everyone. Use `{"users":["example"],"dry_run":true}`
for a targeted manual dry run. Manual jobs bypass the weekly receipts.

#### Rollout from the repository root

1. Review the proposed roster outside a Monday run. Keep personal assignments in a
   git-ignored `digest-slots.local` file containing a JSON object such as
   `{"example":7,"another":10}` with active subscriber IDs and integer hours.
   The file is optional. Explicit entries override saved hours. Omit the file for
   automatic placement. The script uses only profile `litfetch` in `us-east-2`.
2. Run `python3.12 -m scripts.digest_slots --initial digest-slots.local` for a read-only
   preview. Review the minimum projected token balance including the growth scenarios.
3. Deploy both the API and backend via `scripts/deploy.sh` after review. The API must
   maintain roster pointers before backfill. Between deployment and the first Monday
   run, repeat the preview and add `--apply` to index existing accounts and save slots.
   This operation queues no digests. Rerunning it preserves unspecified valid assignments.
4. Check `/aws/lambda/litfetch-dispatch` after 7 AM for projected demand and after
   each slot for its queued count. Check the worker logs after the final slot.
   Review the first four Mondays. If needed, disable the schedule in cdk.json and
   redeploy with `scripts/deploy.sh` before adjusting assignments.

The first slot looks up each active subscriber's peak completed digest from the
previous 30 days. A subscriber without a positive measurement gets a 25,000-token
planning allowance. Existing slots are stable. New signups enter the least loaded
slot on the next Monday roster pass. Paused and deleted accounts are skipped.
The one-time roster backfill includes paused accounts. Until it finishes, the first
slot uses a slower, paced table scan. Afterward it reads the `SCHEDULE#SLOTS`
partition and individual preference and digest records. Rebuild the roster after
any out-of-band import that bypasses DynamoStore.save_preferences.

The planning model assumes 200,000 available tokens at the first slot, refilling
by 200,000 per 24 hours up to that ceiling. It charges each batch at its start.
Other Groq clients, failed attempts and larger searches can reduce real headroom.
Dispatch logs a warning at 10,000 tokens of remaining headroom or less, or 270,000
projected tokens total. When the regular slots would leave at most 10,000 tokens,
the planner includes 1 PM for new assignments. Existing 1 PM assignments stay
in place. If growth comes from previously assigned users, move load explicitly
with the private mapping between rounds. A seventh slot adds
about 8,333 tokens of refill time. If the preview still runs short, reduce demand
or extend further before expecting all jobs to finish on the free tier.

The Groq target is `context.groqTargetTPM` (7,000). Workers and topic previews
reserve prompt estimates plus capped output in one versioned `RATE#GROQ` item.
Charges last 60 seconds from request start and are corrected to provider usage
when available. Estimates can differ from actual tokenization. Local runs use an
in-process window. Kimi uses its own existing retry behavior.

Daily limits, long retry delays and insufficient invocation time cause the worker
to report a failed message to SQS. The next attempt restarts the pipeline. SQS
visibility is unchanged. A hard Lambda timeout can still prevent reporting.
Dry runs may consume tokens and update pacing and scheduling metadata but do not
deliver messages or save paper history.

No new AWS resources. Seven weekly scheduler invocations replace one. The existing
table handles roster reads, receipts and two read/write cycles per successful
Groq call. These share provisioned capacity with the website. Lambda wait time
and extra CloudWatch logs can increase usage. The dispatch timeout is ten minutes
to accommodate the fallback scan. The worker retains its 15-minute timeout.

### Digest usage

The worker records one `digest_usage` event per attempt in `/aws/lambda/litfetch-worker` and saves
the same measurements in the existing DynamoDB table for 90 days. Dry runs log usage without writing
to DynamoDB. `queue_age_ms` is time since SQS accepted the message, including any prior retry delay.
Direct invocations leave it blank. Reported tokens come from successful LLM responses. Request counts
include attempted calls, even when a provider rejects or fails a request.

In CloudWatch Logs Insights, select the worker log group and run:

```sql
fields @timestamp, user, slot, duration_ms, queue_age_ms, input_tokens, output_tokens,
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
