"""The API Lambda, called the way API Gateway calls it (HTTP API v2 events with the claims of a
checked Cognito ID token), against moto's DynamoDB and Parameter Store."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import boto3
import pytest

from api import history_export, http
from digest import env, history, paper, usage
from digest.dynamo_store import DynamoStore

ALICE = {"sub": "alice-0001", "email": "alice@umich.edu"}
BOB = {"sub": "bob-0002", "email": "bob@umich.edu"}
ADMIN = {"sub": "tiger-0003", "email": "tiger@umich.edu", "cognito:groups": "[admins]"}
SETTINGS = {"name": "Alice's digest", "topic": "graph neural networks for spatial omics",
            "sources": {"pubmed": {"enabled": True}}, "delivery": {"email": True}}
WEBHOOK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXX"


def call(method, path, body=None, claims=ALICE, raw=None, query=None):
    event = {"rawPath": path, "requestContext": {"http": {"method": method}}}
    if query:
        event["queryStringParameters"] = query
    if claims:
        event["requestContext"]["authorizer"] = {"jwt": {"claims": claims}}
    if body is not None or raw is not None:
        event["body"] = raw if raw is not None else json.dumps(body)
    r = http.handler(event, None)
    return r["statusCode"], json.loads(r["body"])


@pytest.fixture(autouse=True)
def api(dynamo_table, monkeypatch):
    monkeypatch.setattr(http, "_store", None)
    previous = env.use(env.EnvSecrets())
    yield
    env.use(previous)


def ssm_names():
    ssm = boto3.client("ssm", region_name="us-east-2")
    return {p["Name"]: p["Type"] for p in ssm.get_parameters_by_path(Path="/litfetch")["Parameters"]}


def test_health_needs_no_login_everything_else_does():
    assert call("GET", "/health", claims=None) == (200, {"ok": True})
    assert call("GET", "/me", claims=None)[0] == 401


def test_unknown_routes_and_bad_bodies():
    assert call("GET", "/nope")[0] == 404
    assert call("POST", "/me")[0] == 405
    assert call("PUT", "/me/preferences", raw="{not json")[1]["error"] == "bad_json"
    assert call("PUT", "/me/preferences", raw="[1, 2]")[1]["error"] == "bad_json"


def test_new_user_has_no_settings():
    status, body = call("GET", "/me")
    assert status == 200
    assert body == {"id": "alice-0001", "email": "alice@umich.edu", "admin": False,
                    "settings": None, "has_webhook": False, "paused": False}


def test_save_and_read_back_settings():
    status, body = call("PUT", "/me/preferences", SETTINGS)
    assert status == 200 and body["settings"]["name"] == "Alice's digest"
    assert call("GET", "/me")[1]["settings"]["topic"] == SETTINGS["topic"]
    prefs = DynamoStore().load_preferences("alice-0001").to_sub()
    assert prefs["outputs"]["email"]["to"] == ["alice@umich.edu"]      # their address, from the token
    assert DynamoStore().list_subscribers() == ["alice-0001"]


def test_users_only_see_their_own_settings():
    call("PUT", "/me/preferences", SETTINGS)
    assert call("GET", "/me", claims=BOB)[1]["settings"] is None


@pytest.mark.parametrize("change", [{"model": "x"}, {"outputs": {"slack": {"webhook_env": "SLACK_WEBHOOK_URL"}}},
                                    {"max_papers": 99}, {"topic": None}])
def test_unsafe_or_bad_settings_are_refused(change):
    status, body = call("PUT", "/me/preferences", {**SETTINGS, **change})
    assert status == 400 and body["error"] == "invalid" and body["fields"]


def test_paused_users_are_skipped_by_the_weekly_round():
    call("PUT", "/me/preferences", {**SETTINGS, "paused": True})
    assert call("GET", "/me")[1]["paused"] is True
    assert DynamoStore().list_subscribers() == []


def test_slack_webhook_lifecycle():
    status, body = call("PUT", "/me/preferences", {**SETTINGS, "delivery": {"slack": True}})
    assert status == 400 and "webhook first" in body["message"]
    assert call("PUT", "/me/webhook", {"url": "https://evil.example/hook"})[0] == 400
    assert call("PUT", "/me/webhook", {"url": WEBHOOK}) == (200, {"has_webhook": True})
    assert ssm_names() == {"/litfetch/SLACK_WEBHOOK_alice_0001": "SecureString"}
    me = call("GET", "/me")[1]
    assert me["has_webhook"] is True and WEBHOOK not in json.dumps(me)     # never sent back
    assert call("PUT", "/me/preferences", {**SETTINGS, "delivery": {"slack": True}})[0] == 200
    assert call("DELETE", "/me/webhook") == (200, {"has_webhook": False})
    assert ssm_names() == {}
    assert call("GET", "/me")[1]["settings"]["delivery"]["slack"] is False


def test_cold_start_topic_preview_reads_groq_key_from_parameter_store(monkeypatch):
    from digest import llm, query, sources

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_SECRETS_JSON", raising=False)
    monkeypatch.setattr(query, "_topic_cache", {})
    ssm = boto3.client("ssm", region_name="us-east-2")
    ssm.put_parameter(Name="/litfetch/GROQ_API_KEY", Type="SecureString", Value="groq-test")
    keys = []

    def ask(*args):
        keys.append(env.get("GROQ_API_KEY"))
        return "graph AND omics"

    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(sources.SOURCES["pubmed"], "search", lambda *args: [])
    status, body = call("POST", "/me/preview", SETTINGS)
    assert keys == ["groq-test"]
    assert status == 200 and body["count"] == 0


def test_preview_searches_without_saving(monkeypatch):
    from digest import sources
    seen = {}
    def search_all(sub):
        seen.update(sub)
        return [paper.new("PubMed", f"Paper number {i} about spatial graph learning methods", doi=f"10.1/{i}")
                for i in range(7)], {"PubMed": 7, "arXiv": RuntimeError("429")}
    monkeypatch.setattr(sources, "search_all", search_all)
    status, body = call("POST", "/me/preview", SETTINGS)
    assert status == 200 and body["count"] == 7 and len(body["examples"]) == 5
    assert body["found"] == {"PubMed": 7, "arXiv": "failed: 429"}
    assert seen["candidate_pool"] == 20 and seen["id"] == "alice-0001"
    assert DynamoStore().load_preferences("alice-0001") is None             # nothing saved
    assert call("POST", "/me/preview")[0] == 404                            # no body, nothing saved


def test_preview_includes_all_search_results_with_role_restricted_author_boost(monkeypatch):
    from digest import sources

    papers = [paper.new("PubMed", "Preferred author", authors=["Preferred P"]),
              paper.new("PubMed", "Other author", authors=["Another A"])]
    monkeypatch.setattr(sources, "search_all", lambda sub: (papers, {"PubMed": 2}))

    settings = {**SETTINGS, "ranking": {"preferred_authors": ["Preferred P", "A123"],
                                       "preferred_author_roles_only": True}}
    assert call("PUT", "/me/preferences", settings)[0] == 200
    assert call("GET", "/me")[1]["settings"]["ranking"]["preferred_author_roles_only"] is True
    status, result = call("POST", "/me/preview")
    assert status == 200 and result["count"] == 2
    assert [p["title"] for p in result["examples"]] == ["Preferred author", "Other author"]


def test_test_delivery_sends_to_their_chats_three_times_a_day(monkeypatch):
    from digest.notify import mail, slack
    sent = []
    monkeypatch.setattr(slack, "send", lambda url, text: sent.append(("slack", url)))
    monkeypatch.setattr(mail, "send", lambda to, msg: sent.append(("email", tuple(to))))
    assert call("PUT", "/me/webhook", {"url": WEBHOOK})[0] == 200
    call("PUT", "/me/preferences", {**SETTINGS, "delivery": {"slack": True, "email": True}})
    assert call("POST", "/me/test-delivery") == (200, {"sent": ["slack", "email"], "failed": {}})
    assert sent == [("slack", WEBHOOK), ("email", ("alice@umich.edu",))]     # URL read from Parameter Store
    call("POST", "/me/test-delivery"), call("POST", "/me/test-delivery")
    assert call("POST", "/me/test-delivery")[0] == 429


def test_digests_lists_what_was_sent_newest_first():
    call("PUT", "/me/preferences", SETTINGS)
    a = paper.new("PubMed", "A paper that was sent to Alice last week", doi="10.1/a", journal="J")
    b = paper.new("PubMed", "A candidate that was not sent to Alice", doi="10.1/b", journal="J")
    for p in (a, b):
        p.update(score=0.5, keyword_hits=[], summary="Short summary.")
    DynamoStore().save_history("alice-0001", [a, b], posted=[a])
    (day,) = call("GET", "/me/digests")[1]["digests"]
    assert [p["title"] for p in day["papers"]] == [a["title"]] and day["papers"][0]["summary"] == "Short summary."
    assert call("GET", "/me/digests", claims=BOB)[1]["digests"] == []


def test_digests_show_data_links_only_with_the_setting_on():
    call("PUT", "/me/preferences", SETTINGS)
    a = paper.new("PubMed", "A paper whose expression data are in GEO", doi="10.1/a", pmid="123",
                  databanks=[{"bank": "GEO", "ids": ["GSE1"]}])
    a.update(score=0.5, keyword_hits=[], summary="Short summary.")
    DynamoStore().save_history("alice-0001", [a], posted=[a])
    (day,) = call("GET", "/me/digests")[1]["digests"]
    assert "data_links" not in day["papers"][0]
    assert call("PUT", "/me/preferences", {**SETTINGS, "delivery": {"email": True, "data_links": True}})[0] == 200
    assert call("GET", "/me")[1]["settings"]["delivery"]["data_links"] is True
    (day,) = call("GET", "/me/digests")[1]["digests"]
    assert day["papers"][0]["data_links"] == [
        {"text": "GEO GSE1", "url": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE1"}]


def test_graph_links_a_digest_to_earlier_papers():
    def p(title, doi, refs, oa=None):
        x = paper.new("PubMed", title, doi=doi, journal="J", openalex_id=oa)
        x.update(score=0.5, keyword_hits=[], references=refs, relevance=8)
        return x
    old = p("An earlier paper on spatial graph learning methods", "10.1/old", ["W1", "W2"], oa="W50")
    new = p("This week's paper on spatial graph learning methods", "10.1/new", ["W1", "W2", "W50"])
    store = DynamoStore()
    store.merge_history("alice-0001", history.new_records([old], [old], today="2026-11-02"))
    store.merge_history("alice-0001", history.new_records([new], [new], today="2026-11-09"))
    status, g = call("GET", "/me/graph")
    assert status == 200 and g["date"] == "2026-11-09"
    assert [n["title"] for n in g["nodes"]] == [new["title"], old["title"]]
    assert [(e["shared"], e["direct"]) for e in g["edges"]] == [(2, True)]
    assert call("GET", "/me/graph", query={"date": "2026-11-02"})[1]["nodes"][0]["title"] == old["title"]
    assert call("GET", "/me/graph", query={"date": "2026-11-01"})[1]["error"] == "no_digest"
    assert call("GET", "/me/graph", query={"date": "last week"})[1]["error"] == "invalid"
    assert call("GET", "/me/graph", claims=BOB)[0] == 404              # only ever their own history


def test_delete_account_removes_everything():
    call("PUT", "/me/preferences", SETTINGS)
    call("PUT", "/me/webhook", {"url": WEBHOOK})
    DynamoStore().add_seen("alice-0001", {"x"})
    assert call("DELETE", "/me") == (200, {"deleted_items": 2})
    assert DynamoStore().load_preferences("alice-0001") is None and ssm_names() == {}


def test_invites_are_admin_only():
    assert call("POST", "/admin/invites", {"count": 2})[0] == 403
    status, body = call("POST", "/admin/invites", {"count": 2, "days": 7, "note": "lab"}, claims=ADMIN)
    assert status == 200 and len(body["codes"]) == 2
    invites = call("GET", "/admin/invites", claims=ADMIN)[1]["invites"]
    assert {i["code"] for i in invites} == set(body["codes"]) and invites[0]["created_by"] == "tiger@umich.edu"
    assert call("POST", "/admin/invites", {"count": 500}, claims=ADMIN)[0] == 400


def test_errors_do_not_leak_details(monkeypatch):
    monkeypatch.setattr(http, "_settings_of", lambda user: 1 / 0)
    status, body = call("GET", "/me")
    assert status == 500 and body == {"error": "internal", "message": "something went wrong; it has been logged"}


# ---------- invite requests ----------

REQUEST = {"name": "Ann Lee", "email": "Ann@UMich.edu", "note": "PhD student, cardiology"}


@pytest.fixture
def sent(monkeypatch):
    """Emails the API sends, as (to, subject, text); SMTP login of the bot in the environment."""
    out = []
    def capture(recipients, msg):
        to, = recipients
        if msg["To"]:
            assert msg["To"].addresses[0].addr_spec == to
        out.append((to, msg["Subject"], msg.get_body(("plain",)).get_content()))

    monkeypatch.setattr("digest.notify.mail.send", capture)
    boto3.client("ssm", region_name="us-east-2").put_parameter(      # the API reads Parameter Store
        Name="/litfetch/SMTP_USER", Value="literaturebot@gmail.com", Type="SecureString")
    monkeypatch.setenv("LITFETCH_SITE_URL", "https://site.example/")
    return out


def request(body=REQUEST, ip="1.2.3.4"):
    event = {"rawPath": "/invite-requests", "body": json.dumps(body),
             "requestContext": {"http": {"method": "POST", "sourceIp": ip}}}
    r = http.handler(event, None)
    return r["statusCode"], json.loads(r["body"])


def test_anyone_can_request_an_invite_and_the_bot_is_emailed(sent):
    assert request() == (200, {"ok": True})
    assert [(to, subj) for to, subj, _ in sent] == [("literaturebot@gmail.com", "Invite request: Ann Lee <ann@umich.edu>")]
    assert "PhD student" in sent[0][2] and "https://site.example/admin" in sent[0][2]
    assert request() == (200, {"ok": True}) and len(sent) == 1            # same answer, no second email


def test_invite_request_is_checked(sent):
    assert request({**REQUEST, "email": "not-an-email"})[0] == 400
    assert request({**REQUEST, "name": ""})[0] == 400
    assert request({**REQUEST, "note": "x" * 501})[0] == 400
    assert request({**REQUEST, "website": "http://spam"}) == (200, {"ok": True})   # bot filled the trap
    assert sent == [] and DynamoStore().list_invite_requests() == []


def test_invite_requests_are_limited_per_ip(sent):
    for i in range(http.REQUESTS_PER_IP):
        assert request({**REQUEST, "email": f"p{i}@umich.edu"})[0] == 200
    assert request({**REQUEST, "email": "late@umich.edu"})[0] == 429
    assert request({**REQUEST, "email": "late@umich.edu"}, ip="5.6.7.8")[0] == 200


def test_admin_approves_a_request_and_the_person_gets_a_link(sent):
    request()
    assert call("GET", "/admin/invite-requests")[0] == 403                # admins only
    reqs = call("GET", "/admin/invite-requests", claims=ADMIN)[1]["requests"]
    assert [(r["email"], r["status"]) for r in reqs] == [("ann@umich.edu", "pending")]
    status, body = call("POST", "/admin/invite-requests/approve", {"email": "ann@umich.edu", "days": 7}, claims=ADMIN)
    assert status == 200 and body["emailed"] is True
    assert body["link"] == f"https://site.example/login?invite={body['code']}"
    to, subject, text = sent[-1]
    assert to == "ann@umich.edu" and body["link"] in text and "expires in 7 days" in text
    assert subject == "Your LitFetch invitation | Meng Wang Lab" and "Dear Ann Lee," in text
    invite = next(i for i in DynamoStore().list_invites() if i["code"] == body["code"])
    assert invite["created_by"] == "tiger@umich.edu" and invite["note"] == "request: Ann Lee"
    assert call("POST", "/admin/invite-requests/approve", {"email": "ann@umich.edu"}, claims=ADMIN)[0] == 409


def test_admin_rejects_a_request(sent):
    request()
    assert call("POST", "/admin/invite-requests/reject", {"email": "ann@umich.edu"}, claims=ADMIN) == (200, {"status": "rejected"})
    assert DynamoStore().get_invite_request("ann@umich.edu")["status"] == "rejected"
    assert call("POST", "/admin/invite-requests/reject", {"email": "ann@umich.edu"}, claims=ADMIN)[0] == 409
    assert len(sent) == 1                                                  # only the bot's notice


def test_approval_still_returns_the_code_if_the_email_fails(sent, monkeypatch):
    request()
    monkeypatch.setattr("digest.notify.mail.send", lambda *a: (_ for _ in ()).throw(RuntimeError("SMTP down")))
    status, body = call("POST", "/admin/invite-requests/approve", {"email": "ann@umich.edu"}, claims=ADMIN)
    assert status == 200 and body["emailed"] is False and "SMTP down" in body["email_error"] and body["code"]


EXPORT = "/me/history/export"


def test_ranked_export_preserves_jsonl_schema_and_only_own_papers():
    request = {"range": "all", "view": "ranked"}
    assert call("POST", EXPORT, request, claims=None)[0] == 401
    assert call("PUT", "/me/preferences", SETTINGS)[0] == 200
    author = {"id": "A1", "name": "Lee", "h": 12, "role": "first"}
    sent = paper.new("PubMed", "Delivered", doi="10.1/a", authors=["Lee"], publication_types=["Review"],
                     databanks=[{"bank": "GEO", "ids": ["GSE1"]}])
    sent.update(score=0.954, relevance=0, summary="Original.\nSecond line.", year=2025,
                key_authors=[author], top_author={**author, "private": "hidden"})
    candidate = paper.new("PubMed", "Unsent", doi="10.1/b", abstract="完整\nabstract")
    candidate.update(score=0)
    DynamoStore().save_history(ALICE["sub"], [sent, candidate], posted=[sent])
    status, page = call("POST", EXPORT, request)
    assert status == 200 and page["view"] == "ranked" and page["next_cursor"] is None
    assert "profile" not in page and ALICE["email"] not in json.dumps(page)
    delivered, unsent = sorted(page["records"], key=lambda row: row["rank"])
    fields = ("title score relevance relevance_for rank posted_at first_seen last_seen journal year "
              "journal_citedness preprint review_tagged databanks top_author key_authors keyword_hits "
              "keywords summary abstract link pmid doi arxiv_id openalex_id references sources ids").split()
    assert list(delivered) == list(unsent) == fields
    assert delivered["review_tagged"] is True and delivered["databanks"] == [{"bank": "GEO", "ids": ["GSE1"]}]
    assert unsent["review_tagged"] is False and unsent["databanks"] is None
    assert delivered["top_author"] == author and delivered["key_authors"] == [author]
    assert delivered["score"] == 0.954 and delivered["relevance"] == 0 and delivered["year"] == 2025
    assert delivered["posted_at"] and delivered["summary"] == sent["summary"]
    assert unsent["posted_at"] is None and unsent["summary"] is None
    assert unsent["abstract"] == candidate["abstract"] and unsent["score"] == 0
    assert call("POST", EXPORT, request, claims=BOB)[1]["records"] == []


def test_ranked_export_pages_by_last_seen_and_binds_cursor_to_view(dynamo_table):
    today = datetime.now(timezone.utc).date()
    with dynamo_table.batch_writer() as batch:
        for i in range(104):
            record = {"title": str(i), "first_seen": "2020-01-01", "posted_at": None}
            if i != 103:
                age = 7 if i < 100 else 106 - i
                record["last_seen"] = (today - timedelta(days=age)).isoformat()
            batch.put_item(Item={"PK": "USER#" + ALICE["sub"], "SK": f"HIST#{i:03d}", "record": record})
    request = {"view": "ranked", "range": "week"}
    first = call("POST", EXPORT, request)[1]
    assert first["records"] == [] and first["next_cursor"]
    body = {**request, "cursor": first["next_cursor"]}
    assert call("POST", EXPORT, {**body, "view": "delivered"})[0] == 400
    assert call("POST", EXPORT, body, claims=BOB)[0] == 400
    status, last = call("POST", EXPORT, body)
    assert status == 200 and last["next_cursor"] is None
    assert [r["title"] for r in last["records"]] == ["100", "101", "102"]
    all_history = {**request, "range": "all"}
    cursor = call("POST", EXPORT, all_history)[1]["next_cursor"]
    assert call("POST", EXPORT, {**all_history, "cursor": cursor})[1]["records"][-1]["title"] == "103"


def test_history_export_only_includes_own_deliveries_and_research_settings(monkeypatch):
    from digest import openalex

    assert call("POST", EXPORT, {"range": "all"}, claims=None)[0] == 401
    assert call("PUT", "/me/webhook", {"url": WEBHOOK})[0] == 200
    settings = {**SETTINGS, "delivery": {"slack": True, "email": True}}
    assert call("PUT", "/me/preferences", settings)[0] == 200
    sent = paper.new("PubMed", "Published work", authors=["A. Writer"], doi="https://doi.org/10.1/TEST",
                     publication_types=["Systematic Review"], databanks=[{"bank": "Dryad", "ids": ["10.5061/dryad.1"]}])
    sent.update(score=1, summary="Original.\nSecond line.", relevance=0)
    work = {"id": "https://openalex.org/W1", "publication_date": "2025-01-02",
            "publication_year": 2025, "referenced_works": ["https://openalex.org/W2"],
            "authorships": [{"author": {"id": "https://openalex.org/A1", "display_name": "Ann Writer"}}]}
    monkeypatch.setattr(openalex, "_lookup_works", lambda ps: {paper.key(sent): work})
    openalex.enrich([sent])
    candidate = paper.new("PubMed", "Unsent", doi="10.1/b")
    candidate.update(score=0)
    DynamoStore().save_history(ALICE["sub"], [sent, candidate], posted=[sent])
    status, page = call("POST", EXPORT, {"range": "all"})
    assert status == 200 and page["schema_version"] == 1 and page["next_cursor"] is None
    assert page["profile"]["topic"] == SETTINGS["topic"]
    for private in (ALICE["email"], ALICE["sub"], WEBHOOK, "webhook_env", "delivery", "Unsent", "abstract"):
        assert private not in json.dumps(page)
    row, = page["records"]
    assert row["summary"] == sent["summary"] and row["relevance"] == 0
    pub = row["publication"]
    assert pub["doi"] == "10.1/test" and pub["publication_date"] == "2025-01-02"
    assert pub["authors"] == ["A. Writer"] and pub["author_coverage"] == "byline"
    assert pub["researchers"] == [{"id": "A1", "name": "Ann Writer"}]
    assert pub["references"] == ["W2"]
    assert pub["review_tagged"] is True and pub["databanks"] == [{"bank": "Dryad", "ids": ["10.5061/dryad.1"]}]
    other = call("POST", EXPORT, {"range": "all"}, claims=BOB)[1]
    assert other["records"] == [] and other["profile"] is None


@pytest.mark.parametrize("preset,days", [("week", 7), ("month", 30), ("three_months", 90), ("all", None)])
def test_export_range_boundaries_and_legacy_fields(dynamo_table, preset, days):
    today = datetime.now(timezone.utc).date()
    for age in (-1, 0, 6, 7, 29, 30, 89, 90, 1000):
        record = {"posted_at": (today - timedelta(days=age)).isoformat(), "title": str(age),
                  "key_authors": [{"name": "Lee", "id": "A7"}], "references": []}
        dynamo_table.put_item(Item={"PK": "USER#" + ALICE["sub"], "SK": f"HIST#{age}", "record": record})
    status, page = call("POST", EXPORT, {"range": preset})
    assert status == 200
    start = (today - timedelta(days=days - 1)).isoformat() if days else None
    assert page["range"] == {"preset": preset, "start": start, "end": today.isoformat()}
    pubs = [r["publication"] for r in page["records"]]
    assert sorted(int(p["title"]) for p in pubs) == [
        n for n in (0, 6, 7, 29, 30, 89, 90, 1000) if days is None or n < days]
    assert all(p["authors"] == ["Lee"] and p["author_coverage"] == "key" for p in pubs)
    assert all(p["publication_date"] is None and p["references"] is None for p in pubs)
    assert all(p["review_tagged"] is None and p["databanks"] is None for p in pubs)   # saved before both


def test_export_year_of_weekly_digests(dynamo_table, tmp_path):
    """Exercise the handler with overlapping paper IDs and different private summaries."""
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    for user, owner in [(ALICE, "Alice"), (BOB, "Bob")]:
        settings = {**SETTINGS, "topic": owner + " research interests", "name": owner}
        assert call("PUT", "/me/preferences", settings, claims=user)[0] == 200
        with dynamo_table.batch_writer() as batch:
            for n in range(520):
                week, rank = divmod(n, 10)
                record = {"title": f"Measuring tree cover along urban footpaths in district {n}",
                          "doi": f"10.1234/sample.{n}", "openalex_id": f"W{n+1}",
                          "sources": ["PubMed"], "journal": "Example Journal", "year": 2025,
                          "author_ids": ["A1", f"A{week+2}"], "author_names": ["Lee", f"Chen {week}"]}
                if rank < 5:
                    record.update(posted_at=(now.date() - timedelta(weeks=week)).isoformat(),
                                  summary=f"{owner} sample {n:04d}. The study compared two survey methods.",
                                  rank=rank + 1, relevance=8, references=[f"W{n}"] if rank else [])
                batch.put_item(Item={"PK": "USER#" + user["sub"], "SK": f"HIST#{n:04d}", "record": record})

    with patch.object(history_export, "datetime") as clock:
        clock.now.return_value = now
        alice = call("POST", EXPORT, {"range": "all"})[1]
        bob = call("POST", EXPORT, {"range": "all"}, claims=BOB)[1]
        assert bob["profile"]["topic"] == "Bob research interests"
        assert "Alice" not in json.dumps(bob)
        body = {"range": "all", "cursor": alice["next_cursor"]}
        assert call("POST", EXPORT, body, claims=BOB)[0] == 400
        # A caller can change the sort key, but the token still determines the partition.
        body["cursor"] = {**bob["next_cursor"], "after": "HIST#0100"}
        status, second = call("POST", EXPORT, body, claims=BOB)
        assert status == 200 and second["records"][0]["summary"].startswith("Bob sample 0101")
        assert "Alice" not in json.dumps(second)

        for preset, weeks in [("week", 1), ("month", 5), ("three_months", 13), ("all", 52)]:
            pages = []
            cursor = None
            with usage.capture() as meter:
                for _ in range(6):
                    status, page = call("POST", EXPORT, {"range": preset, "cursor": cursor})
                    assert status == 200
                    pages.append(page)
                    cursor = page["next_cursor"]
                    if not cursor:
                        break
            stats = meter.snapshot(None)
            assert len(pages) == 6 and cursor is None
            assert stats["api_calls"] == {"dynamodb": 7}  # six queries and one profile read
            assert pages[0]["profile"]["topic"] == "Alice research interests"
            assert all(p["profile"] is None for p in pages[1:])
            rows = [row for p in pages for row in p["records"]]
            assert [row["summary"].split(".")[0] for row in rows] == [
                f"Alice sample {10*w+r:04d}" for w in range(weeks) for r in range(5)]
            assert "Bob" not in json.dumps(pages)
            # Keep the synthetic responses in pytest's temporary directory for offline replay.
            (tmp_path / f"{preset}.json").write_text(json.dumps(pages))
            size = sum(len(json.dumps(p).encode()) for p in pages)
            print(preset, len(rows), "papers,", size, "bytes,", stats["duration_ms"], "ms")


def test_export_empty_page_continues_beyond_twenty_dates(dynamo_table):
    with dynamo_table.batch_writer() as batch:
        for n in range(125):
            record = {"title": f"Paper {n}", "posted_at": None if n < 100 else f"2024-01-{n-99:02d}"}
            batch.put_item(Item={"PK": "USER#" + ALICE["sub"], "SK": f"HIST#{n:03d}", "record": record})
    first = call("POST", EXPORT, {"range": "all"})[1]
    assert first["records"] == [] and first["next_cursor"]
    body = {"range": "all", "cursor": first["next_cursor"]}
    assert call("POST", EXPORT, body, claims=BOB)[0] == 400
    assert call("POST", EXPORT, {**body, "range": "week"})[0] == 400
    for change in ({"after": "PREFS"}, {"PK": "USER#bob"}, {"as_of": "bad date"}):
        assert call("POST", EXPORT, {**body, "cursor": {**body["cursor"], **change}})[0] == 400
    status, second = call("POST", EXPORT, body)
    assert status == 200 and second["next_cursor"] is None
    assert len({r["date"] for r in second["records"]}) == 25
    assert second["range"] == first["range"]


@pytest.mark.parametrize("body", [{}, {"range": "year"}, {"range": "all", "user": "bob"},
                                  {"range": "week", "cursor": "bad"}])
def test_export_rejects_invalid_requests(body):
    assert call("POST", EXPORT, body)[0] == 400


def test_export_keeps_author_ids_without_matching_display_names(dynamo_table):
    record = {"posted_at": "2025-06-01", "title": "A study", "authors": ["Lee", "Park"],
              "author_ids": ["A1", "A2", "A3"], "author_names": ["Park"],
              "key_authors": [{"id": "A3", "name": "Chen"}],
              "openalex_id": "https://openalex.org/w41/"}
    dynamo_table.put_item(Item={"PK": "USER#" + ALICE["sub"], "SK": "HIST#1", "record": record})
    status, page = call("POST", EXPORT, {"range": "all"})
    assert status == 200
    pub = page["records"][0]["publication"]
    assert pub["authors"] == ["Lee", "Park"]
    assert pub["researchers"] == [{"id": "A1", "name": "Park"}, {"id": "A2", "name": None},
                                  {"id": "A3", "name": "Chen"}]
    assert pub["openalex_id"] == "W41" and "openalex:W41" in pub["aliases"]


SEND_INVITE = "/admin/invites/send"
BULK = {"email": "A@example.org", "name": "A & B", "code": "ABCDEF0123456789"}


def test_bulk_validation(monkeypatch):
    monkeypatch.setenv("LITFETCH_SITE_URL", "https://site.example")
    with patch("digest.notify.mail.send") as send:
        assert call("POST", SEND_INVITE, BULK)[0] == 403
        assert call("POST", SEND_INVITE, BULK, claims=None)[0] == 401
        for change in ({"days": 0}, {"days": 61}, {"days": True}, {"name": "X\nY"},
                       {"email": "a..b@example.org"}, {"email": "a@-example.org"},
                       {"code": "invalid"}, {"email": "a,b@example.org"}, {"email": "bad"}):
            assert call("POST", SEND_INVITE, {**BULK, **change}, claims=ADMIN)[0] == 400
        monkeypatch.delenv("LITFETCH_SITE_URL")
        assert call("POST", SEND_INVITE, BULK, claims=ADMIN)[0] == 503
        send.assert_not_called()
        assert not DynamoStore().list_invites()


def test_bulk_personalized_messages(monkeypatch):
    monkeypatch.setenv("LITFETCH_SITE_URL", "https://site.example/")
    other = {"email": "b@example.org", "code": "0123456789ABCDEF", "days": 1}
    with patch("digest.notify.mail.send") as send:
        for person in (BULK, other, BULK):
            assert call("POST", SEND_INVITE, person, claims=ADMIN) == (200, {"emailed": True})
        assert send.call_count == 2
        (to, msg), (to2, msg2) = [c.args for c in send.call_args_list]
        assert to == ["a@example.org"] and to2 == ["b@example.org"]
        assert msg["Subject"] == "Your LitFetch invitation | Meng Wang Lab"
        assert msg["To"].addresses[0].display_name == "A & B"
        assert msg["To"].addresses[0].addr_spec == to[0]
        assert msg2["To"] == to2[0]
        plain = msg.get_body(("plain",)).get_content()
        rich = msg.get_body(("html",)).get_content()
        link = "https://site.example/login?invite=" + BULK["code"]
        assert "Dear A & B," in plain and "Dear A &amp; B," in rich
        assert link in plain and f'href="{link}"' in rich and "Create your LitFetch account" in rich
        assert all("Meng Wang Lab at the University of Michigan" in part for part in (plain, rich))
        assert "every Monday" in plain and "14 days" in plain and len(plain.split()) < 100
        second = msg2.get_body(("plain",)).get_content()
        assert second.startswith("Hello,") and "1 day and" in second and other["code"] in second
        assert BULK["code"] not in second and other["code"] not in plain
        store = DynamoStore()
        assert store.use_invite(BULK["code"], to[0])
        assert not store.use_invite(BULK["code"], to[0])
        assert call("POST", SEND_INVITE, BULK, claims=ADMIN)[0] == 409


def test_bulk_retry_reuses_link(monkeypatch):
    monkeypatch.setenv("LITFETCH_SITE_URL", "https://site.example")
    with patch("digest.notify.mail.send", side_effect=[RuntimeError("offline"), None]) as send:
        assert call("POST", SEND_INVITE, BULK, claims=ADMIN)[0] == 502
        for change in ({"email": "other@example.org"}, {"days": 7}):
            assert call("POST", SEND_INVITE, {**BULK, **change}, claims=ADMIN)[0] == 409
        assert call("POST", SEND_INVITE, BULK, claims=ADMIN)[0] == 200
        assert send.call_count == 2
        assert len(DynamoStore().list_invites()) == 1


def test_approval_without_site_keeps_manual_code(sent, monkeypatch):
    request()
    monkeypatch.delenv("LITFETCH_SITE_URL")
    status, body = call("POST", "/admin/invite-requests/approve", {"email": "ann@umich.edu"}, claims=ADMIN)
    assert status == 200 and body["emailed"] and body["link"] is None
    assert f"Invite code: {body['code']}" in sent[-1][2]


def test_admin_pages_are_limited_and_admin_only():
    from digest.dynamo_store import DIRECTORY_MARKER
    store = DynamoStore()
    codes = store.create_invites(21)
    path = "/admin/invites"
    assert call("GET", path, query={"page": ""})[0] == 403
    assert call("GET", path, claims=ADMIN, query={"page": "bad"})[0] == 400
    assert call("GET", path, claims=ADMIN, query={"page": "start"})[0] == 503
    store.table.put_item(Item={**DIRECTORY_MARKER, "complete": True})
    status, first = call("GET", path, claims=ADMIN, query={"page": "start"})
    assert status == 200 and len(first["invites"]) == 20
    assert len(first["next"]) == 64
    status, last = call("GET", path, claims=ADMIN, query={"page": first["next"]})
    assert status == 200 and last["next"] is None
    assert {i["code"] for i in first["invites"] + last["invites"]} == set(codes)
