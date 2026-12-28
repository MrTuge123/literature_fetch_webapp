# Literature Fetch on AWS — Project Spec

Oct 4, 2026 · @Tiger

## Goal and scope

Turn the `slack_post` digest into a website where invited users sign in, set their research preferences, and get a weekly paper digest, all running serverless on AWS for about $0 a month.

**In scope (v1)**

- Invite-only sign-up with email verification
- One preferences form per user, the same fields as `subscribers/_template.yaml`
- Delivery to Slack (the user's own webhook) or email
- Email subscribers get a short notice when a weekly search completes with no
  new papers after deduplication and filtering. If any search source fails,
  skip the empty notice. Other channels only receive digests with papers.
- The weekly digest run moves from GitHub Actions to AWS
- A "preview my query" button and a page of past digests

**Out of scope (v1)**

- Open public sign-up, payments, mobile app
- WeCom delivery (add back later)
- Real-time or daily digests

**Done means:** a lab member you invite can sign up, save preferences, and receive Monday's digest without you touching the repo.

## Decisions

| Area | Choice | Why |
| --- | --- | --- |
| Users | Lab + invited (invite codes) | Caps LLM cost and spam |
| Frontend | React + Vite + TypeScript, static build | Industry standard; Claude Code handles it well |
| Backend | Python 3.12 on Lambda | Reuses the existing `digest/` package |
| Infrastructure as code | AWS CDK in Python | Whole stack in code, rebuildable in one command |
| Database | DynamoDB, single table | Always-free 25 GB; no server to run |
| Auth | Cognito user pool | Always-free up to 10,000 users a month |
| API | API Gateway HTTP API + Cognito JWT authorizer | Checks the login token for you; about $1 per million calls, so effectively $0 |
| Secrets | SSM Parameter Store, SecureString | Standard tier is free; Secrets Manager is not |
| Region | us-east-1 | Every service available; CloudFront certs live there |
| AI coding | Claude Code, one milestone per session | You review each diff before moving on |

## Architecture

&#91;embedded content: architecture · site path and Monday digest path\]

The site only reads and writes settings; the Monday job does the heavy work one user at a time. Both meet at the DynamoDB table and Parameter Store, so neither depends on the other being up.

## Data model

One DynamoDB table, `LitFetch`, with keys `PK` and `SK`. Each user's items share `PK = USER#<cognito sub>`, so one query loads everything about a user.

| Item | PK | SK | Main attributes | Replaces |
| --- | --- | --- | --- | --- |
| Profile | `USER#<sub>` | `PROFILE` | email, display\_name, status (active / paused), created\_at | — |
| Preferences | `USER#<sub>` | `PREFS` | query or topic, interest, sources, journals, days\_back, max\_papers, ranking, outputs, chinese\_summary, updated\_at | `subscribers/<name>.yaml` |
| Seen paper | `USER#<sub>` | `SEEN#<paper id>` | first\_sent\_at, ttl (auto-delete after 1 year) | `seen/<name>.json` |
| Ranked paper | `USER#<sub>` | `HIST#<paper id>` | merged paper record, summary, references and earliest delivery date (`posted_at`) | `history/` |
| Digest usage | `USER#<sub>` | `DIGEST#<UTC timestamp>#<uuid>` | provider token counts, API attempts, duration, SQS message age, outcome, 90-day TTL | CloudWatch also logs each attempt |
| Invite | `INVITE#<code>` | `META` | created\_by, used\_by, expires\_at | — |
| Invite request | `INVREQ#<email>` | `META` | status, requested_at, ttl | — |
| Admin directory | `ADMIN#INVITE` or `ADMIN#INVREQ` | SHA-256 of target PK | target PK, request ttl if applicable | — |

- **Admin lists** use a directory query and batch reads of at most 20 original records per API page. The UI starts with `?page=start`, follows `next` until null, and loads requests before codes. Each new invite or request writes a pointer first. A missing target is ignored. Signup and approval still update the original items.
- **First rollout** via `scripts/deploy.sh` or `scripts/deploy.sh LitFetchApi` runs a paced, resumable scan after CDK succeeds. It adds missing directory pointers without overwriting originals. The new UI shows a setup message until the completion marker is saved. If interrupted, rerun the deployment or, after the new API is live, run `python3.12 -m scripts.index_invites --profile litfetch` from the repo root. Later deploys check the marker and skip the scan. Use the updated CLI script to create codes.
- **Webhook URLs never go in the table.** Store each one in Parameter Store at `/litfetch/webhooks/<sub>` as a SecureString. The table only records that one exists.
- **Validation:** one Pydantic model, `Preferences`, is the single source of truth. The API, the digest Lambda, and a YAML import script all use it.
- **Finding active users:** a Scan on `SK = PREFS` is fine at lab scale (under 100 users). Add an index later if needed.
- **Migration:** a one-off script loads the current `subscribers/*.yaml` and `seen/*.json` into the table.

## API

One Lambda (`api`) behind an HTTP API serves every route. It uses AWS Lambda Powertools for routing and logging. Every route except the health check requires a Cognito login token; the user id always comes from the token, never from the request body.

| Method | Path | Does | Notes |
| --- | --- | --- | --- |
| GET | `/health` | Returns ok | No login |
| GET | `/me` | Profile + preferences | Creates the profile on first call |
| PUT | `/me/preferences` | Validate and save preferences | 400 with field errors if invalid |
| PUT | `/me/webhook` | Save Slack webhook URL to Parameter Store | Must start with `https://hooks.slack.com/` |
| DELETE | `/me/webhook` | Remove webhook |  |
| POST | `/me/preview` | Run the query only, return match count + 5 titles | No LLM calls; 25 s limit |
| POST | `/me/test-delivery` | Send a short test message | Rate limit: 3 a day |
| GET | `/me/digests` | List past digests, newest first | Latest 20 delivery dates; `data_links` per paper when that setting is on |
| POST | `/me/history/export` | Read one page of delivered or ranked papers for export | Cognito JWT required. See the history export contract below. |
| GET | `/me/graph?date=` | How one digest's papers link to earlier ones (shared references) | Reads history only; no OpenAlex or LLM calls |
| DELETE | `/me` | Delete account and all items |  |
| POST | `/admin/invites/send` | Admin only. Email one single-use link per request. The Admin page previews up to 20 recipients and retries failed sends with the same code. |
| POST | `/admin/invites` | Create invite codes | Cognito `admins` group only |

**Invite check:** a Cognito pre-sign-up Lambda rejects sign-ups without a valid, unused invite code and marks the code used.

**Errors:** JSON `{"error": "<code>", "message": "..."}` with 400 / 401 / 403 / 404 / 429 / 500.

### History export contract (v1)

For Markdown, JSON and PDF, call `loadResearchHistory(range)` in `web/src/historyExport.ts`
to obtain the canonical `ResearchHistory` object in memory. Its
`schema_version` is 1. The UTC `export_date` and inclusive `range` come from the first
page. The presets `week`, `month` and `three_months` cover 7, 30 and 90 dates
including today. `all` has a null start date. The filter uses delivery date, not
publication date.

- `profile` is the current research configuration or null. It excludes account,
  credential and delivery fields. Treat research interests and history as private.
- `publications` contains deduplicated metadata, source links, aliases and cached
  OpenAlex IDs. Author coverage distinguishes a source byline, key authors only
  and unavailable authors. A null reference list means citation coverage is unknown.
- `digests` lists dates oldest first. Each ranked entry references a publication by
  `publication_id` and retains its recorded summary and relevance score. The store
  merges repeated sightings and preserves only the first delivery date. Exports
  cannot reconstruct overwritten snapshots or missing historical metadata.

Send `{"range":"week"}` to start. Pass the same range and the returned `next_cursor`
as `cursor` in the next POST body until `next_cursor` is null, even after an empty
page. The cursor is private pagination state and must stay out of URLs, logs and files.
The first page includes the profile. Each page reads at most 100 history items before
filtering. The end date stays fixed across pages, but concurrent writes are not
isolated by a database snapshot.

The authenticated route uses the existing API Gateway, Lambda and provisioned table.
There is no separate fixed route fee. Each page uses an API request, a Lambda
invocation and a DynamoDB Query. The first page also reads preferences. The table
sorts by paper ID, so even a short range reads the user's history partition under
`HIST#`. Extra bylines and dates enlarge delivered records. Export makes no external
academic or LLM requests and creates no server-side files.

#### Ranked paper export (JSONL)

Send `{"range":"all","view":"ranked"}` to the same endpoint to include papers
that were ranked but never sent. Keep the view and range fixed across pages.
The default view is `delivered`. Cursors are scoped to user, view, end date and range.
Ranked pages skip the profile read and include the stored abstracts, which can
increase response size. They use the same table and Lambda with no new AWS resources.

The same 7, 30 and 90 day presets apply to `last_seen` in UTC. All history also
includes legacy rows without a ranking date. The store keeps one merged record
per paper. A null `posted_at` means the paper was never delivered.
The browser sorts by `first_seen` and rank, then writes one JSON object per line
in UTF-8 with a final newline. The 28 fields in `api/history_export.py`'s
`RANKED_FIELDS` are fixed. The file contains no profile, graph or page metadata.

#### Research relationships

The browser builds `graph.nodes` and `graph.edges` after resolving publication aliases
across all pages. It uses cached OpenAlex data from the selected deliveries only.
The graph includes isolated papers and researchers. It does not use the display
graph's link limits or add candidates from outside the export.

- A `paper` node uses the canonical publication ID. Its `reference_coverage` is
  `available` when at least one usable reference is cached, even if every target
  falls outside the selected history. Otherwise coverage is `unknown`. A missing
  edge does not establish that a paper has no citations.
- A `citation` edge points from the citing paper to the cited paper. Its provenance
  records OpenAlex `referenced_works` and the matched work IDs. Delivery order and
  shared references do not establish a citation. Self-links after merging are omitted.
- A `researcher` node uses an ID such as `openalex:A123` and lists the canonical
  IDs of that author's papers. Names without IDs stay in the metadata. Older
  records may identify only key authors, so collaboration coverage can be partial.
- A `coauthorship` edge is undirected. Its provenance records OpenAlex
  `authorships` and every supporting publication ID. Each pair appears once.
  Authors must occur together in a single record, even when multiple versions
  of a paper merge. The graph contains no AI-inferred relationships.

#### History files

Use `downloadHistory(range, format, content)` from `web/src/historyDownload.ts` to
retrieve all pages and start a browser download. Choose `jsonl` for ranked papers,
or `markdown`, `json` and `pdf` for deliveries.
To generate several files from the same delivery data, use `historyFile(history, format, content)`
and pass the resulting File to `saveHistoryFile`. The browser releases the
temporary object URL after download initiation. Retrieval and generation errors
propagate to the caller before any file is offered.

All seven content options default to true. `selectHistory` applies the selection once
for all three renderers. A full JSON file matches the v1 model. In a filtered file,
omission means excluded and null means unavailable. Delivery dates, titles, ranks
and internal publication IDs remain so entries can be identified.

| Option | Included fields |
| --- | --- |
| `summaries` | Original per-paper summaries |
| `metadata` | Byline, author coverage, journal and publication date or year |
| `links` | Publication URLs, sources, DOI, other publication IDs and aliases |
| `relevance` | Each recorded relevance score, including zero |
| `profile` | Current research interests, queries and preferences |
| `citations` | Directed edges and reference coverage. Raw work IDs also require links. |
| `collaborations` | Researcher identities, coauthorship edges and supporting papers |

With links off, stable SHA-256 identifiers replace publication IDs throughout
the file. The selection filters fields, not mentions inside retained text.
For example, an original summary may still mention an author or a URL.
Markdown and PDF number papers in reading order. The reports place the research
profile after the digests and relationships. The PDF shows directed citations
and undirected coauthorships in separate vector diagrams with numbered keys.
Each panel fits up to eight nodes and nine edges. A node can repeat across
panels so no verified relationships are dropped.

PDF generation runs in the browser. The app loads pdfmake and its embedded
fonts only for PDF downloads, with additional local Noto font subsets for
East Asian text when present. It does not send report content to a PDF service.
Publication and DOI links are clickable. Rendering never fetches their targets.

#### Export verification and cost

The offline test uses two accounts with the same 520 paper IDs and different
profiles and summaries. Each has 52 weekly digests with five delivered papers
and five unsent candidates per week. The last digest falls on the export date.
Run the handler test from the repository root to print timings and response sizes.

```sh
python3.12 -m pytest -q -s tests/test_http.py -k year_of_weekly
(cd web && npm test)
```

One local run produced the results below. Handler time covers all six calls
against moto. Browser time runs from clicking Download to Chromium starting
the download, replaying the synthetic responses from pytest's temporary directory.
These are separate measurements. The first PDF also loaded the PDF module.

| Range | Papers | Response bytes | Handler | Markdown | JSON | PDF |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 7 days | 5 | 5,712 | 65 ms | 54 ms | 58 ms | 226 ms |
| 30 days | 25 | 19,846 | 122 ms | 55 ms | 53 ms | 118 ms |
| 90 days | 65 | 48,314 | 290 ms | 53 ms | 55 ms | 156 ms |
| All history | 260 | 188,058 | 810 ms | 58 ms | 60 ms | 318 ms |

All 12 files preserved the expected summaries in delivery order. Each download
used six POSTs, six DynamoDB queries, one preferences read and no academic or
LLM calls. A shorter range reduced response bytes but left query count unchanged.
[DynamoDB applies filters after reading](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Query.Other.html).
Larger records can reach the 1 MB page limit earlier. Concurrent exports share
the table's [10 provisioned read units](https://aws.amazon.com/dynamodb/pricing/provisioned/)
with other requests and can be throttled.

For 1,000 downloads of this size in Ohio, budget about **$0.017** for 6,000
[HTTP API requests](https://aws.amazon.com/api-gateway/pricing/) ($1 per million)
and [Lambda](https://aws.amazon.com/lambda/pricing/) ($0.20 per million requests
plus $0.0000133334 per GB-second). This assumes the existing 512 MB Arm function
bills 250 ms per page. Production latency and billing were not measured.
At $0.09/GB, the all-history response bodies would add about $0.016 if the
[transfer allowance](https://aws.amazon.com/ec2/pricing/on-demand/) is exhausted.
The browser creates the files locally. This estimate excludes credits, static
assets, authentication, preflight requests, retries and logging. It assumes
unchanged provisioned capacity and adds no new AWS resources.

## Frontend

A React + Vite single-page app, built to static files in S3 and served through CloudFront. Login uses the Amplify JS library's `Auth` module with your Cognito pool; Amplify Hosting itself is not used.

| Page | Path | Shows |
| --- | --- | --- |
| Landing | `/` | What it does, Sign in, Sign up with invite code |
| Sign up / sign in | `/login` | Email + password, email verification code, invite code |
| Preferences | `/settings` | The form below, Save, Preview, Send test |
| Past digests | `/digests` | Export digests as Markdown, JSON or PDF, or all ranked papers as JSONL |
| Account | `/account` | Pause digests, delete account |
| Admin | `/admin` | Create invite codes (admins only) |

**Export History** opens a dialog on Past digests. It defaults to Markdown,
the past 30 days and all seven content options. With no deliveries, the dialog
defaults to JSONL. This format uses a fixed schema instead of content options.
Choices stay in memory while
the page is open. All history includes deliveries beyond the 20 dates displayed.
A range with no deliveries offers a chance to change the range without saving an
empty file. Cancel, Escape and closing the dialog stop pending requests and
prevent the file from downloading. A failed export can be retried in place.

**Preferences form** (fields mirror `_template.yaml`):

1. **Topic:** a choice between a plain-English topic or an advanced boolean query, plus an optional interest sentence
2. **Sources:** checkboxes for PubMed (always on), Europe PMC, OpenAlex, Semantic Scholar, arXiv
3. **Filters:** journals (tag input), days back (1–30), max papers (1–10)
4. **Ranking:** preferred authors, preferred journals, key words (tag inputs), literature reviews, minimum relevance (0–10 slider), minimum author h-index. An optional checkbox limits the preferred-author score boost to first, co-first, or confirmed corresponding authors.
5. **Delivery:** Slack (webhook URL, write-only) and / or email; Chinese summary toggle per channel; Show data links (off by default)

Built with React Hook Form + Zod for client-side checks; the server re-checks with Pydantic.

The **Literature reviews** control saves `ranking.review_preference`. Neutral is the
default for existing and new users. Less and More multiply only the relevance
component by 0.8 and 1.2, respectively, before ranking and checking the minimum.
The adjusted value can exceed 10. Cached and displayed AI scores stay on the
original 0–10 scale. Unscored papers receive no adjustment. None excludes tagged
reviews even for preferred authors or journals, before scoring or summarization.

An **Advanced** section (hidden while None is selected) gives labeled reviews their
own minimum relevance, author h-index and journal citedness
(`ranking.review_min_relevance`, `review_min_author_h_index`,
`review_min_journal_citedness`). A blank box means the same minimum as other papers
and is not stored; a filled one replaces the article minimum for reviews, so it can be
stricter or looser. A review's own minimum relevance is checked against the score shown
(0–10), before Less or More; without one, the adjusted score meets the article minimum
as above. Preferred authors and journals still bypass all minimums, preprints skip the
journal minimum, and papers OpenAlex can't match follow `keep_unmatched`. The browser
sends these only when set, like `review_preference`.

Reviews, systematic and scoping reviews, meta-analyses and network meta-analyses
are identified from PubMed, Europe PMC, Semantic Scholar and OpenAlex publication
types. One matching label on a merged paper suffices. Papers without a matching
label, including arXiv-only entries, are unchanged. Preview applies None using
search metadata. The weekly job also checks the existing OpenAlex enrichment.

History records keep the label as `review_tagged`, so both export views carry it.
A label found in any run is kept when records merge. Records saved before the field
existed have none, and export it as null (unknown).

Records also keep `databanks`, PubMed's data links (its Secondary Source IDs), as
`[{"bank": "GEO", "ids": ["GSE1"]}]`. They come from the PubMed record the search
already fetches, so they cost no extra request. `[]` means PubMed lists none, which
says little: most papers state data availability only in the full text. Null means
no PubMed record was read: the paper came from another source, or was saved before
the field existed. A ClinicalTrials.gov entry is a trial registration, not shared data.
Links found in any run are kept when records merge. The JSON export lists them with
the links, so excluding links excludes them too.

The **Show data links** setting (`delivery.data_links`, saved as `data_links` on each
output like `chinese_summary`) adds a "Data links" line under a paper in the digest and
on Past digests, only for papers that have any. Off by default. The browser sends it only
when on, like `review_preference`. Each ID is linked by its shape, not by the bank name,
which PubMed sometimes gets wrong: DOIs (figshare, Dryad, PDB), `NCT` trial numbers, GEO
series and samples, BioProject, dbGaP studies and SRA runs. Any other ID, and a bank
with more than 3 IDs, links to the paper's PubMed page, which lists them all.

## Digest pipeline refactor

The weekly run becomes one small job per user, because a Lambda stops after 15 minutes and today's run takes up to 45.

1. **Schedule** — EventBridge checks hourly. Monday 7 AM in `America/New_York` opens the week. Configure `digestStartHour` and `groqTargetTPM` in `infra/cdk.json`.
2. **Dispatch** — Queue all active subscribers immediately, priority IDs first, then shortest estimated workloads. Hourly checks enqueue only unfinished work eligible for resumption. Scheduled messages include `user`, `week`, `tick` and `dry_run`.
3. **Queue** — `litfetch-jobs.fifo` uses one message group, 90-minute visibility and a failed queue after two receives for genuine failures.
4. **Worker** — Batch size one, 15-minute timeout. Workers and topic previews share a rolling 7,000-token target. A daily quota pause saves progress and acknowledges the message. Resume from the checkpoint on the next hourly pass.
5. **Delivery** — Slack and/or email, with seen and history updates. See [weekly recovery and rollout](../infra/README.md#monday-backlog-and-groq-pacing).

**Code changes in `digest/`**

- Split "load config" from "run": a function `run_subscriber(prefs, store, secrets)` that never touches files directly.
- A `Store` interface with two versions: `FileStore` (today's `seen/` and `history/` folders, for local runs) and `DynamoStore`.
- API keys come from Parameter Store at cold start instead of `.env` (keep `.env` for local).
- `python main.py --subscriber <name>` keeps working locally, so you can debug without AWS.
- Add `pytest` tests for `run_subscriber` with a fake store and a mocked LLM before moving anything.

**Cut-over:** run AWS and GitHub Actions side by side for two Mondays (AWS sending only to a test Slack channel), compare outputs, then disable the GitHub workflow.

## Security and cost guardrails

**Security**

- [ ] MFA on your AWS Builder ID (two devices) and a recovery email
- [ ] Least privilege: each Lambda gets its own role that touches only its table, queue and parameters (CDK `grant_*` methods do this)
- [ ] No secrets in code or in the frontend bundle; `.env` stays in `.gitignore`
- [ ] User id comes only from the login token; every DynamoDB key is built from it
- [ ] Webhook URLs are write-only in the UI and never returned by the API
- [x] S3 bucket private, readable only through CloudFront (Origin Access Control)
- [x] CORS on the API allows only the CloudFront domain (plus localhost:5173 until `-c localDev=off`)
- [ ] API throttling: 10 requests per second per route

**Cost**

- [ ] Billing alarms at $1 and $5, plus an AWS Budget with email alerts
- [ ] Serverless only: no EC2, RDS, NAT Gateway, or public IPv4 addresses
- [ ] Cap active users at 30 in config until LLM cost is measured
- [x] Log each digest's LLM token count to the `DIGEST#` item
- [ ] Review digest usage monthly
- [ ] CloudWatch log retention: 14 days
- [ ] Before the Free plan's 6 months end, upgrade to the Paid plan so always-free services continue
- [ ] `cdk destroy` tears everything down if you ever want to stop

## Build plan

Start with M0 today: set up the AWS account safely, before writing any code. Each milestone ends with something you can see working, and gets its own git branch, Claude Code session and commit.

**How to vibe code each milestone**

- Export this doc to Markdown as `docs/SPEC.md` in the repo, and add a `CLAUDE.md` that says: "Follow docs/SPEC.md. Python 3.12, CDK in `infra/`, frontend in `web/`. Explain every AWS resource you add. Never put secrets in code."
- Start each session in **plan mode**; read the plan and ask "why" about anything unclear before approving.
- After each diff, ask Claude Code: "Explain what this does line by line and what it costs on AWS."
- Run the Verify step yourself before moving on.

### M0 — AWS account and tools (1 evening)

- **Context:** the account uses AWS's new "projects" sign-in. You sign in with an AWS Builder ID to the project **Index Zero**; there is no separate root login or IAM Identity Center to set up
- **Learn:** Builder ID vs IAM, MFA, AWS Budgets, temporary CLI credentials (`aws login`), CLI profiles
- **Do (by hand, no AI):** account menu → **Profile** → **Security**: add a recovery email, register two MFA devices (Mac Touch ID passkey + phone authenticator); console search "Budgets" → a zero-spend budget and a $5 monthly budget; install AWS CLI 2.32+ and Node 20+, `npm i -g aws-cdk`; `aws login --profile litfetch` (choose Index Zero in the browser); `cdk bootstrap --profile litfetch`
- **Later (M2):** the console's "Copy agent prompt" connects Claude Code to the project through AWS's MCP server; do it after budgets are set
- **Verify:** `aws sts get-caller-identity --profile litfetch` returns your project's account id

### M1 — Refactor the pipeline locally (no AWS)

- **Learn:** Pydantic models, dependency injection (the `Store` interface), pytest with mocks
- **Prompt:** "Read docs/SPEC.md, sections Data model and Digest pipeline refactor. Plan how to add a `Preferences` Pydantic model, a `Store` interface with `FileStore`, and `run_subscriber(prefs, store, secrets)`, keeping `main.py --subscriber` behavior identical. Add pytest tests with a mocked LLM."
- **Verify:** `pytest` passes; `python main.py --subscriber _slack_test` posts the same digest as before

### M2 — CDK app + DynamoDB + migration

- **Learn:** CDK apps, stacks and constructs, `cdk synth / diff / deploy`, DynamoDB keys and single-table design
- **Prompt:** "Create a CDK Python app in `infra/` with the `LitFetch` table from the spec (on-demand billing, TTL on `ttl`, point-in-time recovery off). Then write `scripts/migrate_yaml.py` that loads `subscribers/*.yaml` and `seen/*.json` into it via `DynamoStore`."
- **Verify:** `cdk diff` shows only the table; after the migration, the DynamoDB console shows your lab's `PREFS` and `SEEN#` items

### M3 — Digest worker on Lambda

- **Learn:** Lambda packaging (CDK `PythonFunction` or a container), IAM roles, Parameter Store, CloudWatch Logs
- **Prompt:** "Add the worker Lambda from the spec: 15-min timeout, reads API keys from Parameter Store under `/litfetch/`, runs `run_subscriber` for one user id from the event. Grant only the permissions it needs."
- **Do by hand:** put your Moonshot / Groq / NCBI / OpenAlex keys and the test webhook into Parameter Store as SecureStrings
- **Verify:** invoke it from the console with your own user id; the test Slack channel gets a digest; logs show token counts

### M4 — Schedule, dispatch and queue

- **Learn:** EventBridge Scheduler, SQS, dead-letter queues, reserved concurrency
- **Prompt:** "Add the dispatch Lambda, the `digest-jobs` SQS queue with a DLQ, and a Mondays 7:00 America/New\_York schedule, as in the spec. Worker batch size 1, reserved concurrency 1."
- **Verify:** run the schedule once by hand; every active user gets processed one at a time; a forced failure lands in the DLQ

### M5 — Login and API

- **Learn:** Cognito user pools, JWTs, HTTP API authorizers, Lambda Powertools routing, CORS
- **Prompt:** "Add a Cognito user pool with email sign-in, an `admins` group, and a pre-sign-up Lambda that checks invite codes. Then the `api` Lambda with the routes in the spec behind an HTTP API with a Cognito JWT authorizer. Tests for every route."
- **Verify:** create a user with an invite code via the CLI, get a token, and `curl` `GET /me` and `PUT /me/preferences`; a bad token gets 401

### M6 — Frontend, running locally

- **Learn:** React components and state, React Router, forms with React Hook Form + Zod, calling an API with a login token
- **Prompt:** "Create a Vite React TypeScript app in `web/` with the pages in the spec. Use Amplify JS Auth only for Cognito. Read the API URL and pool ids from `.env.local`. Keep styling simple (Tailwind)."
- **Verify:** `npm run dev`; sign up with an invite, fill the form, Preview shows matching titles, Send test reaches Slack

### M7 — Deploy the website

- **Learn:** S3 static hosting, CloudFront, Origin Access Control, cache invalidation
- **Prompt:** "Add a CDK stack that deploys `web/dist` to a private S3 bucket behind CloudFront with OAC and SPA routing (404 → index.html). Lock the API's CORS to the CloudFront domain."
- **Verify:** the `*.cloudfront.net` URL works on your phone; the S3 bucket URL itself is denied

### M8 — Email delivery and past digests

- **Learn:** SES identities, sandbox vs production access, email HTML
- **Do by hand:** verify a sender email in SES; request production access
- **Prompt:** "Add email delivery via SES to the worker and the Past digests page."
- **Verify:** a test user with email-only delivery gets Monday's digest

### M9 — Cut-over and monitoring (no CI)

- **Decided:** no GitHub Actions. Deploys run from the laptop with `scripts/deploy.sh` (tests, build, `cdk deploy`).
- **Do:** `infra/cdk.json` holds `schedule` and `dryRun`; the alarm email lives in `~/.cdk.json`. `scripts/sync_slack_post.sh` brings slack_post's latest settings, seen and history into DynamoDB.
- **Phases** (docs/CUTOVER.md): A. schedule on + dry run for 1–2 Mondays next to slack_post; B. disable slack_post's workflow, sync, dry run off.
- **Verify:** Monday's logs show every subscriber's digest with no errors; after B, the lab gets the digest from AWS and nothing twice

## Open questions

- [ ] Who pays for Kimi once more people join: you, the lab, or a cap per user?
- [ ] Lab-wide digest (today's `wang_lab.yaml` to one shared Slack channel): a special "group" user owned by you, or a real group feature?
- [ ] Should users bring their own Slack webhook, or should you install one Slack app for the lab?
- [ ] Custom domain (about $15 a year) or the free `*.cloudfront.net` address?
- [ ] Share LLM work across users with overlapping topics (rank each paper once) — needed above about 30 users
- [ ] Keep WeCom delivery? It is in the current code but out of scope for v1
