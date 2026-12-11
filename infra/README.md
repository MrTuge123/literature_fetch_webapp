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
| `LitFetchBackend` | `litfetch-weekly` schedule (Mon 7:00 New York, off until M9) → `litfetch-dispatch` Lambda → `litfetch-jobs.fifo` queue (failed twice → `litfetch-jobs-failed.fifo`) → `litfetch-worker` Lambda (one user at a time). `litfetch-alerts` SNS topic + 3 alarms (failed job, dispatch error, posting failed). |

### Digest usage

The worker records one `digest_usage` event per attempt in `/aws/lambda/litfetch-worker` and saves
the same measurements in the existing DynamoDB table for 90 days. Dry runs log usage without writing
to DynamoDB. `queue_age_ms` is time since SQS accepted the message, including any prior retry delay.
Direct invocations leave it blank. Reported tokens come from successful LLM responses. Request counts
include attempted calls, even when a provider rejects or fails a request.

In CloudWatch Logs Insights, select the worker log group and run:

```sql
fields @timestamp, duration_ms, queue_age_ms, input_tokens, output_tokens,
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
