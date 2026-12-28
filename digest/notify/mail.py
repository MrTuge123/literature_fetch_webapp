"""Email, sent one of two ways:

    SMTP   locally and in GitHub Actions (e.g. a Gmail account with an app password)
    SES    on AWS Lambda: Amazon Simple Email Service. The CDK stacks set LITFETCH_EMAIL_VIA=ses
           and allow the Lambdas to send from identities verified in SES.

SMTP sender account (secrets, shared by all subscribers):
    SMTP_HOST      smtp.gmail.com
    SMTP_PORT      587 (STARTTLS, default) or 465 (SSL)
    SMTP_USER      literaturebot99@gmail.com
    SMTP_PASSWORD  the 16-character app password (spaces are ignored)
    SMTP_FROM      optional, defaults to SMTP_USER
SES sender (Parameter Store /litfetch/SES_FROM):
    SES_FROM       an address (or an address at a domain) verified in SES, us-east-2
Recipients, per subscriber under outputs.email:
    to: [a@umich.edu, b@umich.edu]      and/or
    to_env: EMAIL_TO_WANG_LAB           (a secret holding comma-separated addresses)
Digest recipients are Bcc'd. Invitations address one recipient directly.
"""
import datetime as dt
import html
import os
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr

from digest import env, paper, usage
from digest.notify.format import (CONNECTIONS_TITLE, DATA_LABEL, ZH_LABEL, connection_lines, date_range,
                                  digest_title, impact_line, review_label, stats_line, takeaway_lines)

NAME = "Email"
SENDER_NAME = "LitFetch: Paper Digest"
REQUIRED = {"smtp": ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"), "ses": ("SES_FROM",)}
SES_BATCH = 50                       # SES takes at most 50 recipients per message


def via():
    """'ses' when LITFETCH_EMAIL_VIA=ses (set on the Lambdas by the CDK stacks), else 'smtp'."""
    return "ses" if os.getenv("LITFETCH_EMAIL_VIA", "").strip().lower() == "ses" else "smtp"


def destination(cfg):
    """(recipients, None) or (None, what's missing)."""
    to = cfg.get("to") or []
    to = [to] if isinstance(to, str) else list(to)
    if cfg.get("to_env") and (not isinstance(cfg["to_env"], str) or "@" in cfg["to_env"]):
        return None, ("to_env must be the NAME of a secret (e.g. EMAIL_TO_WANG_LAB); "
                      "put addresses under to: instead")
    if cfg.get("to_env"):
        to += [a.strip() for a in (env.get(cfg["to_env"]) or "").split(",") if a.strip()]
    missing = [n for n in REQUIRED[via()] if not env.get(n)]
    if not to:
        return None, "it has no recipients (outputs.email.to or to_env)"
    if missing:
        verb = "isn't" if len(missing) == 1 else "aren't"
        where = ("Parameter Store /litfetch/" if via() == "ses"
                 else ".env locally, GitHub secrets in Actions")
        return None, f"{', '.join(missing)} {verb} set ({where})"
    return to, None


# Colors / fonts (inline styles only: email clients ignore <style> blocks and external CSS)
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
INK, MUTED, FAINT, LINE, ACCENT, BG = "#1f2328", "#57606a", "#8c959f", "#e4e7eb", "#1a5fb4", "#f3f4f6"
SOURCE_NAMES = ["PubMed", "Europe PMC", "OpenAlex", "Semantic Scholar", "arXiv"]


def _authors(p, n=3):
    """'Wei Li, Meng Wang, Bo Chen … Yu Zhao' (first n, then the last author)."""
    a = p.get("authors") or []
    return ", ".join(a) if len(a) <= n + 1 else ", ".join(a[:n]) + " … " + a[-1]


def _chip(text, fg, bg):
    return (f'<span style="display:inline-block;padding:2px 8px;margin:0 4px 4px 0;border-radius:10px;'
            f'background:{bg};color:{fg};font-size:12px;line-height:18px">{html.escape(text)}</span>')


def _byline_html(p):
    color, bg = ("#116349", "#e5f6ef") if p.get("review_tagged") else (MUTED, BG)
    # Inline children wrap naturally in narrow clients without flex support.
    return (f'<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;'
            f'font-size:12px;line-height:18px;margin-top:3px">'
            f'<span style="color:{MUTED};margin-right:6px">{html.escape(_authors(p))}</span>'
            f'<span style="display:inline-block;color:{color};background:{bg};border-radius:10px;'
            f'padding:1px 8px;margin:2px 0">{review_label(p)}</span></div>')


def _data_html(p):
    links = paper.data_links(p)
    if not links:
        return ""
    items = " · ".join(f'<a href="{html.escape(u)}" style="color:{ACCENT};text-decoration:none">'
                       f'{html.escape(t)}</a>' for t, u in links)
    return (f'<div style="color:{MUTED};font-size:12px;line-height:18px;margin-top:3px">'
            f'{DATA_LABEL}: {items}</div>')


def _takeaway_html(p):
    if not p.get("takeaway"):
        return ""
    zh = ""
    if p.get("summary_zh") and p.get("takeaway_zh"):
        zh = (f'<div lang="zh-Hans" style="margin-top:5px;color:{MUTED}">'
              f'<strong>核心要点</strong>　{html.escape(p["takeaway_zh"])}</div>')
    return (f'<div style="background:#f1f7ff;border-left:3px solid {ACCENT};border-radius:4px;'
            f'margin:8px 0 12px;padding:10px 13px;font-size:14px;line-height:21px;color:{INK}">'
            f'<strong style="display:block;margin-bottom:3px;font-size:12px;color:{ACCENT}">'
            f'Major Takeaway</strong>{html.escape(p["takeaway"])}{zh}</div>')


def _paper_html(i, p):
    e = html.escape
    title_url = paper.url(p)
    journal = p["journal"].replace(" (preprint)", "")
    chips = _chip("Preprint", "#8a5300", "#fff4d6") if p.get("preprint") else ""
    chips += "".join(_chip(k, "#0b4a8b", "#e7f0fb") for k in p.get("keyword_hits", []))
    meta = f'<span style="font-style:italic">{e(journal)}</span>' if journal else ""
    if p.get("top_author"):
        a = p["top_author"]
        meta += (f' &nbsp;·&nbsp; {e(a["name"])} <span style="color:{FAINT}">'
                 f'(h-index {a["h"]}, {e(a["role"])})</span>')
    buttons = "".join(
        f'<a href="{e(u)}" style="display:inline-block;margin:0 6px 0 0;padding:6px 12px;border-radius:6px;'
        f'font-size:13px;text-decoration:none;'
        + (f'background:{ACCENT};color:#ffffff;' if j == 0 else f'border:1px solid {LINE};color:{ACCENT};')
        + f'">{e(label)}{" →" if j == 0 else ""}</a>'
        for j, (label, u) in enumerate(paper.links(p)))
    zh = (f'<p style="color:{INK};font-size:14px;line-height:22px;margin:0 0 12px">'
          f'<span style="color:{MUTED}">{e(ZH_LABEL)}</span>{e(p["summary_zh"])}</p>') if p.get("summary_zh") else ""
    return f"""
<tr><td style="padding:22px 28px;border-top:1px solid {LINE}">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
    <td valign="top" width="34" style="padding-top:2px">
      <div style="width:24px;height:24px;border-radius:12px;background:{BG};color:{MUTED};font-size:12px;
                  font-weight:600;line-height:24px;text-align:center">{i}</div></td>
    <td valign="top">
      <a href="{e(title_url)}" style="color:{INK};font-size:16px;font-weight:600;line-height:22px;
         text-decoration:none">{e(p["title"])}</a>
      <div style="color:{MUTED};font-size:13px;line-height:19px;margin-top:4px">{meta}</div>
      {_byline_html(p)}{_data_html(p)}
      <div style="margin-top:8px">{chips}</div>
      {_takeaway_html(p)}
      <p style="color:{INK};font-size:14px;line-height:21px;margin:6px 0 12px">{e(p["summary"])}</p>{zh}
      <div>{buttons}</div>
    </td></tr></table>
</td></tr>"""


def build(top, sub, context=None):
    """One email, either a short plain-text notice or the HTML and plain-text digest.
    context (optional): {"candidates": int, "found": {source name: count or error},
    "overview": str or None, "overview_zh": str or None, "connections": see digest/connections.py}."""
    if not top:
        msg = EmailMessage()
        msg["Subject"] = "LitFetch · No new papers this week"
        msg.set_content("No new papers matched your preferences this week. We'll check again next week.")
        return [msg]

    context = context or {}
    today = dt.date.today()
    n = len(top)
    subject = f"{n} new paper{'s' * (n != 1)} for {sub['name']} · {today:%b} {today.day}"
    searched = [s for s in SOURCE_NAMES if isinstance((context.get("found") or {}).get(s), int)] \
        or [s for s in SOURCE_NAMES if s in {x for p in top for x in p.get("sources", [])}]
    stats = stats_line(top, context)
    overview, overview_zh = context.get("overview"), context.get("overview_zh")
    conn = connection_lines(context["connections"]) if context.get("connections") else []
    e = html.escape

    # --- plain text
    text = [digest_title(sub), f"{date_range(sub)} · {stats}", ""]
    if overview:
        text += ["Overview: " + overview, ""] + ([ZH_LABEL + overview_zh, ""] if overview_zh else [])
    for i, p in enumerate(top, 1):
        byline = " · ".join(filter(None, (_authors(p), review_label(p))))
        text += [f"{i}. {p['title']}", f"   {impact_line(p)}", f"   {byline}"]
        if paper.data_links(p):
            text += [f"   {DATA_LABEL}: " + " · ".join(f"{t} <{u}>" for t, u in paper.data_links(p))]
        text += ["   " + line for line in takeaway_lines(p)]
        text += ["", "   " + p["summary"], ""]
        if p.get("summary_zh"):
            text += ["   " + ZH_LABEL + p["summary_zh"], ""]
        text += [f"   {label}: {u}" for label, u in paper.links(p)] + [""]
    if conn:
        text += [CONNECTIONS_TITLE] + conn + [""]
    text += ["Searched: " + ", ".join(searched)]

    # --- HTML
    preheader = e(overview or (top[0]["title"] if top else ""))
    overview_html = ""
    if overview:
        zh = f'<div style="margin-top:6px">{e(ZH_LABEL)}{e(overview_zh)}</div>' if overview_zh else ""
        overview_html = f"""
    <tr><td style="padding:0 28px 22px">
      <div style="background:{BG};border-radius:8px;padding:14px 16px;color:{INK};font-size:14px;line-height:21px">
        <span style="font-weight:600">Overview</span> &nbsp;{e(overview)}{zh}</div>
    </td></tr>"""
    conn_html = ""
    if conn:
        rows = "".join(f'<div style="margin-top:4px">{e(x)}</div>' for x in conn)
        conn_html = f"""
    <tr><td style="padding:18px 28px 6px;border-top:1px solid {LINE}">
      <div style="background:{BG};border-radius:8px;padding:14px 16px;color:{INK};font-size:13px;line-height:20px">
        <div style="font-weight:600;font-size:14px">{e(CONNECTIONS_TITLE)}</div>{rows}</div>
    </td></tr>"""
    body = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(subject)}</title></head>
<body style="margin:0;padding:0;background:{BG}">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{preheader}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{BG}">
<tr><td align="center" style="padding:24px 12px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="max-width:640px;background:#ffffff;border-radius:10px;font-family:{FONT}">
    <tr><td style="padding:26px 28px 20px">
      <div style="color:{ACCENT};font-size:12px;font-weight:600;letter-spacing:1px;text-transform:uppercase">
        Paper digest</div>
      <div style="color:{INK};font-size:24px;font-weight:700;line-height:30px;margin-top:6px">{e(sub["name"])}</div>
      <div style="color:{MUTED};font-size:14px;margin-top:4px">{e(date_range(sub))} · {e(stats)}</div>
    </td></tr>{overview_html}
    {"".join(_paper_html(i, p) for i, p in enumerate(top, 1))}{conn_html}
    <tr><td style="padding:18px 28px 24px;border-top:1px solid {LINE};color:{FAINT};font-size:12px;line-height:18px">
      Searched {e(", ".join(searched))}. Ranked by relevance (judged by an AI model), author h-index, journal impact and keyword matches;
      summaries are written by an AI model and may contain mistakes.<br>
      Sent automatically by the {e(sub["name"])} paper digest. Reply to this email to stop receiving it.
    </td></tr>
  </table>
</td></tr></table></body></html>"""

    msg = EmailMessage()
    msg["Subject"] = subject
    msg.set_content("\n".join(text))
    msg.add_alternative(body, subtype="html")
    return [msg]


def preview(msg):
    """What --dry-run prints."""
    return f"Subject: {msg['Subject']}\n\n{msg.get_body(('plain',)).get_content()}"


def _connect(host, port, ctx):
    if port == 465:
        return smtplib.SMTP_SSL(host, port, context=ctx, timeout=60)
    server = smtplib.SMTP(host, port, timeout=60)
    server.starttls(context=ctx)
    return server


def _address(msg, sender, recipients):
    """Keep an explicit To only for a message addressed to its sole recipient."""
    del msg["From"]
    msg["From"] = formataddr((SENDER_NAME, sender))
    to = msg.get("To")
    if not (len(recipients) == 1 and to and len(to.addresses) == 1
            and to.addresses[0].addr_spec == recipients[0]):
        del msg["To"]
        msg["To"] = msg["From"]


def send(recipients, msg):
    """Send the message to every recipient, through SES or SMTP (see via())."""
    if via() == "ses":
        return _send_ses(list(recipients), msg)
    return _send_smtp(list(recipients), msg)


def _ses_client():
    import boto3
    client = boto3.client("sesv2", region_name=os.getenv("AWS_REGION", "us-east-2"))
    usage.count_boto_calls(client, "sesv2")
    return client


def _send_ses(recipients, msg):
    """One SES SendEmail call per 50 recipients, with the message as built (raw MIME)."""
    from botocore.exceptions import BotoCoreError, ClientError
    sender = env.get("SES_FROM")
    if not sender:
        raise RuntimeError("SES_FROM isn't set (Parameter Store /litfetch/SES_FROM)")
    _address(msg, sender, recipients)
    raw = msg.as_bytes()
    client = _ses_client()
    for i in range(0, len(recipients), SES_BATCH):
        try:
            client.send_email(FromEmailAddress=sender,
                              Destination={"ToAddresses": recipients[i:i + SES_BATCH]},
                              Content={"Raw": {"Data": raw}})
        except ClientError as e:
            err = e.response.get("Error", {})
            hint = (" (while SES is in its sandbox, every recipient must be a verified identity too)"
                    if "not verified" in err.get("Message", "") else "")
            raise RuntimeError(f"SES refused it: {err.get('Code')}: {err.get('Message')}{hint}") from e
        except BotoCoreError as e:                         # e.g. no network or credentials
            raise RuntimeError(f"couldn't reach SES ({e})") from e


def _send_smtp(recipients, msg):
    """Send via SMTP_PORT; if the server can't be reached, retry and also try Gmail's other
    port (587 STARTTLS <-> 465 SSL), since some networks (VPNs, campus Wi-Fi) block one of them."""
    host, port = env.get("SMTP_HOST"), int(env.get("SMTP_PORT") or 587)
    user, password = env.get("SMTP_USER"), (env.get("SMTP_PASSWORD") or "").replace(" ", "")
    sender = env.get("SMTP_FROM") or user
    _address(msg, sender, recipients)
    ctx = ssl.create_default_context()
    ports = [port] + [p for p in (587, 465) if p != port and port in (587, 465)]
    attempts = [(p, wait) for wait in (0, 15) for p in ports]     # every port, then again after 15 s
    for i, (p, wait) in enumerate(attempts):
        time.sleep(wait if p == ports[0] else 0)
        usage.record_call("smtp")
        try:
            with _connect(host, p, ctx) as server:
                server.login(user, password)
                server.send_message(msg, from_addr=sender, to_addrs=recipients)
            return
        except smtplib.SMTPAuthenticationError:
            raise                                          # wrong password: retrying won't help
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError) as e:
            if i == len(attempts) - 1:
                raise
            print(f"  Email: {host}:{p} failed ({e}); trying again...")
