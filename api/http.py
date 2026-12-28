"""API Lambda: everything the website calls, behind API Gateway (HTTP API).

Every route except GET /health needs a Cognito ID token (API Gateway checks it before this code
runs). The user is whoever the token says: their id is the token's `sub`, so a request can only
ever read or change that user's own items.

    GET    /health                 {"ok": true}                            no login
    GET    /me                     account, settings (or null), has_webhook, paused
    PUT    /me/preferences         save settings (api/settings.py UserSettings)
    PUT    /me/webhook             save their Slack webhook URL (Parameter Store, never returned)
    DELETE /me/webhook             remove it (and switch Slack off)
    POST   /me/preview             search with their settings now: counts + 5 titles, no LLM ranking
    POST   /me/test-delivery       a short test message to their chats (3 a day)
    GET    /me/digests             papers they were sent, newest first
    POST   /me/history/export      one page of delivered or ranked papers for export
    GET    /me/graph?date=Y-M-D    how that digest's papers link to earlier ones (default: the latest)
    DELETE /me                     delete their account and everything stored for it
    GET    /admin/invites          list invite codes                       admins only
    POST   /admin/invites/send     email one invitation {"name", "email", "days", "code"}
    POST   /admin/invites          make invite codes {"count", "days", "note"}
    POST   /invite-requests        ask for an invite {"name", "email", "note"}  no login; emails the bot
    GET    /admin/invite-requests  list requests, pending first             admins only
    POST   /admin/invite-requests/approve  {"email", "days"}: make a code, email them the sign-up link
    POST   /admin/invite-requests/reject   {"email"}

Errors: {"error": "<code>", "message": "..."} with 400 / 401 / 403 / 404 / 405 / 429 / 500.
"""
import base64
import html
import json
import os
import re
import traceback
from email.headerregistry import Address
from email.message import EmailMessage

from pydantic import ValidationError

from api.settings import UserSettings, from_preferences, to_preferences, webhook_secret
from digest import env

SSM_PREFIX = os.getenv("LITFETCH_SSM_PREFIX", "/litfetch/")
WEBHOOK_RE = re.compile(r"^https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{10,200}$")
TEST_MESSAGES_PER_DAY = 3
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REQUESTS_PER_DAY = 20            # invite requests from everyone together, per day
REQUESTS_PER_IP = 3              # ... and from one IP address, per day
MAX_BODY = 64 * 1024
ROUTES = {}

_store = _secrets = _ssm = None


class HttpError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class User:
    def __init__(self, claims):
        self.id = claims.get("sub")
        self.email = claims.get("email")
        groups = claims.get("cognito:groups") or ""
        if isinstance(groups, str):                       # API Gateway sends lists as "[a b]"
            groups = groups.strip("[]").replace(",", " ").split()
        self.admin = "admins" in groups


def route(method, path, *, login=True, admin=False):
    def register(fn):
        ROUTES[(method, path)] = (fn, login, admin)
        return fn
    return register


def _deps():
    global _store, _secrets, _ssm
    if _store is None:
        import boto3
        from digest.dynamo_store import DynamoStore
        from digest.ssm_secrets import ParameterStoreSecrets
        _store, _secrets = DynamoStore(), ParameterStoreSecrets()
        _ssm = boto3.client("ssm", region_name=os.getenv("AWS_REGION", "us-east-2"))
        env.use(_secrets)
    return _store, _secrets, _ssm


def _reply(status, body):
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def _body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    if len(raw) > MAX_BODY:
        raise HttpError(400, "too_large", "request body over 64 KB")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise HttpError(400, "bad_json", "the request body isn't valid JSON")
    if not isinstance(data, dict):
        raise HttpError(400, "bad_json", "the request body must be a JSON object")
    return data


def _has_webhook(user):
    _, _, ssm = _deps()
    try:
        ssm.get_parameter(Name=SSM_PREFIX + webhook_secret(user.id))
        return True
    except ssm.exceptions.ParameterNotFound:
        return False


def _settings_of(user):
    """(UserSettings or None, paused) from their PREFS item."""
    store, _, _ = _deps()
    prefs = store.load_preferences(user.id)
    if prefs is None:
        return None, False
    paused = (store.profile(user.id) or {}).get("paused", False)
    return from_preferences(prefs, paused=paused), paused


# ---------- routes ----------

@route("GET", "/health", login=False)
def health(user, event):
    return {"ok": True}


@route("GET", "/me")
def me(user, event):
    settings, paused = _settings_of(user)
    return {"id": user.id, "email": user.email, "admin": user.admin,
            "settings": settings.model_dump() if settings else None,
            "has_webhook": _has_webhook(user), "paused": paused}


@route("PUT", "/me/preferences")
def save_preferences(user, event):
    store, _, _ = _deps()
    settings = UserSettings.model_validate(_body(event))
    try:
        prefs = to_preferences(user.id, user.email, settings, _has_webhook(user))
    except ValueError as e:
        raise HttpError(400, "invalid", str(e))
    store.save_preferences(prefs, paused=settings.paused, email=user.email)
    return {"settings": settings.model_dump(), "paused": settings.paused}


@route("PUT", "/me/webhook")
def save_webhook(user, event):
    _, _, ssm = _deps()
    url = str(_body(event).get("url") or "").strip()
    if not WEBHOOK_RE.match(url):
        raise HttpError(400, "invalid", "that isn't a Slack incoming-webhook URL "
                                        "(https://hooks.slack.com/services/...)")
    ssm.put_parameter(Name=SSM_PREFIX + webhook_secret(user.id), Value=url, Type="SecureString",
                      Overwrite=True, Tier="Standard")
    return {"has_webhook": True}


@route("DELETE", "/me/webhook")
def delete_webhook(user, event):
    store, _, ssm = _deps()
    try:
        ssm.delete_parameter(Name=SSM_PREFIX + webhook_secret(user.id))
    except ssm.exceptions.ParameterNotFound:
        pass
    settings, paused = _settings_of(user)
    if settings and settings.delivery.slack:                  # don't leave Slack on with no webhook
        settings.delivery.slack = False
        store.save_preferences(to_preferences(user.id, user.email, settings, False),
                               paused=paused, email=user.email)
    return {"has_webhook": False}


@route("POST", "/me/preview")
def preview(user, event):
    """Search with the settings in the body (or the saved ones): what would be found right now.
    Search only (no relevance scoring or summaries), so it fits API Gateway's 30-second limit."""
    from digest import paper, rate_limiter, sources
    store, _, _ = _deps()  # Inline settings skip _settings_of, but topic searches still need Parameter Store.
    body = _body(event)
    if body:
        settings = UserSettings.model_validate(body)
    else:
        settings, _ = _settings_of(user)
        if settings is None:
            raise HttpError(404, "no_settings", "save your settings first, or send them in the body")
    settings.delivery.slack = False                           # preview never posts
    sub = to_preferences(user.id, user.email, settings, False).to_sub()
    sub["candidate_pool"] = 20
    try:
        # Interactive previews share the budget but cannot wait a full minute.
        import time
        deadline = time.monotonic() + 18
        with rate_limiter.shared(store.table, lambda: int((deadline - time.monotonic()) * 1000),
                                 margin_ms=3000):
            papers, report = sources.search_all(sub)
    except rate_limiter.Deferred:
        raise HttpError(429, "busy", "Groq is busy. Try again in a minute.")
    except RuntimeError as e:                                 # every source failed
        raise HttpError(502, "sources_down", str(e))
    return {"found": {name: (n if isinstance(n, int) else f"failed: {n}"[:200]) for name, n in report.items()},
            "count": len(papers),
            "examples": [{"title": p["title"], "journal": p["journal"], "link": paper.url(p)} for p in papers[:5]]}


@route("POST", "/me/test-delivery")
def test_delivery(user, event):
    store, _, _ = _deps()
    from digest.notify import mail, slack
    settings, _ = _settings_of(user)
    if settings is None:
        raise HttpError(404, "no_settings", "save your settings first")
    if not (settings.delivery.slack or settings.delivery.email):
        raise HttpError(400, "invalid", "switch on Slack or email first")
    if not store.take_quota(user.id, "test", TEST_MESSAGES_PER_DAY):
        raise HttpError(429, "too_many", f"at most {TEST_MESSAGES_PER_DAY} test messages a day")
    text = f"Literature Fetch test message for {settings.name}: your digest will arrive here."
    sent, failed = [], {}
    if settings.delivery.slack:
        try:
            slack.send(env.get(webhook_secret(user.id)), text)
            sent.append("slack")
        except Exception as e:                                # report it, don't crash
            failed["slack"] = str(e)[:200]
    if settings.delivery.email:
        msg = EmailMessage()
        msg["Subject"] = "Literature Fetch test message"
        msg.set_content(text)
        try:
            mail.send([user.email], msg)
            sent.append("email")
        except Exception as e:
            failed["email"] = str(e)[:200]
    return {"sent": sent, "failed": failed}


@route("GET", "/me/digests")
def digests(user, event):
    """Papers they were sent, grouped by the day they were sent, newest first (last 20 days).
    With the data links setting on, each paper also has data_links: [{text, url}]."""
    from digest import paper
    store, _, _ = _deps()
    prefs = store.load_preferences(user.id)
    outputs = (prefs.to_sub().get("outputs") or {}) if prefs else {}
    show_data = any((o or {}).get("data_links") for o in outputs.values())
    days = {}
    for r in store.load_history(user.id):
        if r.get("posted_at"):
            p = {"title": r["title"], "link": r.get("link"), "journal": r.get("journal"),
                 "summary": r.get("summary"), "relevance": r.get("relevance"), "rank": r.get("rank")}
            if show_data:
                p["data_links"] = [{"text": t, "url": u} for t, u in paper.data_links(r)]
            days.setdefault(r["posted_at"], []).append(p)
    return {"digests": [{"date": d, "papers": sorted(ps, key=lambda p: p["rank"] or 0)}
                        for d, ps in sorted(days.items(), reverse=True)[:20]]}


@route("POST", "/me/history/export")
def export_history(user, event):
    from api.history_export import ExportRequest, InvalidCursor, read_page
    request = ExportRequest.model_validate(_body(event))
    store, _, _ = _deps()
    try:
        return read_page(store, user.id, request)
    except InvalidCursor as e:
        raise HttpError(400, "invalid", str(e)) from e


@route("GET", "/me/graph")
def paper_graph(user, event):
    """How the papers sent on ?date= link to earlier ones through shared references (digest/graph.py).
    Reads history only: no OpenAlex or LLM calls."""
    from digest import graph
    store, _, _ = _deps()
    date = str((event.get("queryStringParameters") or {}).get("date") or "").strip() or None
    if date and not DATE_RE.match(date):
        raise HttpError(400, "invalid", "date must look like 2026-11-09")
    prefs = store.load_preferences(user.id)
    out = graph.build(store.load_history(user.id), date, prefs.to_sub() if prefs else None)
    if out is None:
        raise HttpError(404, "no_digest", f"no digest was sent on {date}" if date else "no digest has been sent yet")
    return out


@route("DELETE", "/me")
def delete_me(user, event):
    store, _, ssm = _deps()
    removed = store.delete_user(user.id)
    try:
        ssm.delete_parameter(Name=SSM_PREFIX + webhook_secret(user.id))
    except ssm.exceptions.ParameterNotFound:
        pass
    pool = os.getenv("LITFETCH_USER_POOL_ID")
    if pool:
        import boto3
        boto3.client("cognito-idp", region_name=os.getenv("AWS_REGION", "us-east-2")).admin_delete_user(
            UserPoolId=pool, Username=user.id)
    return {"deleted_items": removed}


def _admin_list(event, store, field, read_page, read_all):
    params = event.get("queryStringParameters") or {}
    if "page" not in params:  # support older clients during rollout
        return {field: read_all()}
    cursor = params["page"]
    if cursor == "start":
        cursor = None
    if not cursor and not store.directory_ready():
        raise HttpError(503, "indexing", "Invitation directory setup is incomplete. Retry after deployment finishes.")
    if cursor and not re.fullmatch("[a-f0-9]{64}", cursor):
        raise HttpError(400, "invalid", "Invalid page cursor.")
    items, following = read_page(cursor)
    return {field: items, "next": following}


@route("GET", "/admin/invites", admin=True)
def list_invites(user, event):
    store, _, _ = _deps()
    return _admin_list(event, store, "invites", store.invite_page, store.list_invites)


@route("POST", "/admin/invites", admin=True)
def make_invites(user, event):
    store, _, _ = _deps()
    body = _body(event)
    count, days = int(body.get("count", 1)), int(body.get("days", 14))
    if not (1 <= count <= 20 and 1 <= days <= 60):
        raise HttpError(400, "invalid", "count must be 1-20 and days 1-60")
    codes = store.create_invites(count, days, created_by=user.email or user.id,
                                 note=str(body.get("note", ""))[:200])
    return {"codes": codes, "days": days}


# ---------- invite requests ----------

def _site():
    """The website's address, for sign-up links (set by the API stack)."""
    return os.getenv("LITFETCH_SITE_URL", "").rstrip("/")


def _bot_address():
    """The address digests are sent from: where invite requests are reported."""
    from digest.notify import mail
    if mail.via() == "ses":
        return env.get("SES_FROM")
    return env.get("SMTP_FROM") or env.get("SMTP_USER")


def _send_email(to, subject, text):
    from digest.notify import mail
    msg = EmailMessage()
    msg["Subject"] = subject
    msg.set_content(text)
    mail.send([to], msg)


def _request_email(body):
    email = str(body.get("email") or "").strip().lower()
    if len(email) > 254 or not EMAIL_RE.match(email):
        raise HttpError(400, "invalid", "enter a valid email address")
    return email


def _invitation_message(name, email, code, days, link):
    name = " ".join(name.split())
    duration = "1 day" if days == 1 else f"{days} days"
    action = "Create your LitFetch account"
    paragraphs = [
        f"Dear {name}," if name else "Hello,",
        "Thank you for your interest in LitFetch!",
        "Developed by the Meng Wang Lab at the University of Michigan, LitFetch helps researchers "
        "stay up to date with newly published papers through personalized weekly digests.",
        "Please use the link below to create your account." if link else "Use this code to sign up.",
        None if link else f"Invite code: {code}",
        "Once registered, save your research interests in Settings to receive your digest every Monday.",
        f"Your invitation expires in {duration} and can only be used once.",
        "Best,\nThe LitFetch Team\nMeng Wang Lab\nUniversity of Michigan",
    ]
    msg = EmailMessage()
    msg["To"] = Address(display_name=name, addr_spec=email)
    msg["Subject"] = "Your LitFetch invitation | Meng Wang Lab"
    msg.set_content("\n\n".join(p or f"{action}: {link}" for p in paragraphs))
    button = (f'<a href="{html.escape(link or "")}" style="display:inline-block;padding:12px 20px;'
              'background:#4338ca;color:white;border-radius:6px;text-decoration:none;'
              f'font-weight:bold">{action}</a>')
    body = "".join("<p>" + (html.escape(p).replace("\n", "<br>") if p else button) + "</p>"
                   for p in paragraphs)
    msg.add_alternative(f'<div style="font:16px/1.5 Arial,sans-serif;color:#1f2937">{body}</div>',
                        subtype="html")
    return msg


@route("POST", "/admin/invites/send", admin=True)
def send_invite(user, event):
    from digest.notify import mail

    body = _body(event)
    email = _request_email(body)
    name, days, code = body.get("name", ""), body.get("days", 14), body.get("code")
    local, domain = email.split("@")
    if (local.startswith(".") or local.endswith(".") or ".." in local
            or any(label.startswith("-") or label.endswith("-") or len(label) > 63 for label in domain.split("."))
            or not re.fullmatch(r"[a-z0-9_%+.'-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}", email)):
        raise HttpError(400, "invalid", "Enter a single email address.")
    if not isinstance(name, str) or len(name) > 80 or not name.isprintable() or "@" in name:
        raise HttpError(400, "invalid", "Enter a name of up to 80 characters.")
    if type(days) is not int or not 1 <= days <= 60:
        raise HttpError(400, "invalid", "Enter 1 to 60 days.")
    if not isinstance(code, str) or not re.fullmatch("[A-F0-9]{16}", code):
        raise HttpError(400, "invalid", "Invalid invitation code.")
    if not _site():
        raise HttpError(503, "configuration", "The signup site URL is missing.")
    store, _, _ = _deps()
    state = store.prepare_email_invite(code, email, days, user.email or user.id)
    if state == "unavailable":
        raise HttpError(409, "unavailable", "This link is no longer available.")
    if state == "ready":
        msg = _invitation_message(name, email, code, days, f"{_site()}/login?invite={code}")
        try:
            mail.send([email], msg)
        except Exception as exc:
            raise HttpError(502, "send_failed", "Email could not be sent.") from exc
        store.mark_invite_emailed(code)
    return {"emailed": True}


@route("POST", "/invite-requests", login=False)
def request_invite(user, event):
    """Anyone can ask for an invite. The answer is the same whether or not they asked before,
    so the form can't be used to find out who has. The request is emailed to the bot's address
    (or ADMIN_EMAIL if that secret is set); an admin approves it on the Admin page."""
    store, _, _ = _deps()
    body = _body(event)
    if str(body.get("website") or "").strip():          # a field people never see; bots fill it in
        return {"ok": True}
    name, note = str(body.get("name") or "").strip(), str(body.get("note") or "").strip()
    email = _request_email(body)
    if not 1 <= len(name) <= 80:
        raise HttpError(400, "invalid", "enter your name (at most 80 characters)")
    if len(note) > 500:
        raise HttpError(400, "invalid", "the note can be at most 500 characters")
    ip = ((event.get("requestContext") or {}).get("http") or {}).get("sourceIp") or "unknown"
    if not (store.take_quota("_public", f"invite-request-ip-{ip}", REQUESTS_PER_IP)
            and store.take_quota("_public", "invite-request", REQUESTS_PER_DAY)):
        raise HttpError(429, "too_many", "too many requests today; please try again tomorrow")
    if store.request_invite(email, name, note):
        to = env.get("ADMIN_EMAIL") or _bot_address()
        site = _site()
        text = (f"{name} <{email}> asked for a Literature Fetch invite.\n\n"
                f"Note: {note or '(none)'}\n\n"
                f"Approve or reject it on the Admin page: {site + '/admin' if site else 'the website /admin'}\n")
        try:
            if to:
                _send_email(to, f"Invite request: {name} <{email}>", text)
        except Exception as e:                            # the request is saved either way
            print(f"Warning: couldn't email the invite request ({e})")
    return {"ok": True}


@route("GET", "/admin/invite-requests", admin=True)
def list_invite_requests(user, event):
    store, _, _ = _deps()
    return _admin_list(event, store, "requests", store.request_page, store.list_invite_requests)


@route("POST", "/admin/invite-requests/approve", admin=True)
def approve_invite_request(user, event):
    """Make a code, mark the request approved and email the person their sign-up link."""
    store, _, _ = _deps()
    body = _body(event)
    email, days = _request_email(body), int(body.get("days", 14))
    if not 1 <= days <= 60:
        raise HttpError(400, "invalid", "days must be 1-60")
    req = store.get_invite_request(email)
    if not req or req["status"] != "pending":
        raise HttpError(409, "not_pending", "no pending request from that address")
    (code,) = store.create_invites(1, days, created_by=user.email or user.id, note=f"request: {req['name']}")
    req = store.decide_invite_request(email, "approved", user.email or user.id, code)
    if req is None:                                       # decided by someone else just now
        raise HttpError(409, "not_pending", "that request was just decided")
    link = f"{_site()}/login?invite={code}" if _site() else None
    from digest.notify import mail
    try:
        mail.send([email], _invitation_message(req["name"], email, code, days, link))
        emailed, problem = True, None
    except Exception as e:
        emailed, problem = False, str(e)[:200]
    return {"code": code, "link": link, "emailed": emailed, "email_error": problem}


@route("POST", "/admin/invite-requests/reject", admin=True)
def reject_invite_request(user, event):
    store, _, _ = _deps()
    email = _request_email(_body(event))
    if store.decide_invite_request(email, "rejected", user.email or user.id) is None:
        raise HttpError(409, "not_pending", "no pending request from that address")
    return {"status": "rejected"}


# ---------- entry point ----------

def handler(event, context):
    ctx = event.get("requestContext") or {}
    method, path = (ctx.get("http") or {}).get("method", ""), event.get("rawPath", "")
    match = ROUTES.get((method, path))
    if match is None:
        known = any(p == path for _, p in ROUTES)
        return _reply(405 if known else 404, {"error": "method_not_allowed" if known else "not_found",
                                              "message": f"{method} {path}"})
    fn, login, admin = match
    claims = ((ctx.get("authorizer") or {}).get("jwt") or {}).get("claims") or {}
    user = User(claims)
    try:
        if login and not user.id:
            raise HttpError(401, "unauthorized", "sign in first")
        if admin and not user.admin:
            raise HttpError(403, "forbidden", "admins only")
        return _reply(200, fn(user, event))
    except HttpError as e:
        return _reply(e.status, {"error": e.code, "message": e.message})
    except ValidationError as e:
        from digest.prefs import problems
        return _reply(400, {"error": "invalid", "message": "; ".join(problems(e)), "fields": problems(e)})
    except Exception:
        traceback.print_exc()
        return _reply(500, {"error": "internal", "message": "something went wrong; it has been logged"})
