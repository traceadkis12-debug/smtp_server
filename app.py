#!/usr/bin/env python3
"""Web wrapper around the notice sender. Flask API + background job runner.

Pacing, logging, dedupe and the letter itself all live here. The browser only
pastes addresses and polls for status. GAP is enforced server-side.

  gunicorn -w 1 --threads 8 --timeout 120 -b 0.0.0.0:$PORT app:app

Run with a SINGLE worker (-w 1) so the in-memory job table is shared.
"""

import hashlib
import html
import json
import os
import random
import re
import smtplib
import ssl
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, jsonify, redirect, request

HOST = os.getenv("SMTP_HOST", "smtp.zoho.com")
PORT = int(os.getenv("SMTP_PORT", "465"))
USER = os.getenv("SMTP_USER", "")
PASSWORD = os.getenv("SMTP_PASS", "")
BRAND = os.getenv("SMTP_FROM_NAME", "Ghaii Alerts")
LEGAL = os.getenv("SMTP_LEGAL_NAME", "CLOUD 84 HOLDINGS LLC")
POSTAL = os.getenv("SMTP_POSTAL", "")
MARK = os.getenv("BRAND_MARK", "")
REPLY_TO = os.getenv("SMTP_REPLY_TO", "") or USER
LINK_BASE = os.getenv("DOC_LINK_BASE", "https://nizlo.ghaii.com/")
VIEW_BASE = os.getenv("VIEW_BASE", LINK_BASE)
UNSUB_BASE = os.getenv("UNSUB_BASE", "https://ghaii.com/unsub")

PUBLIC_BASE = os.getenv("PUBLIC_BASE", "").rstrip("/")
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT = os.getenv("TG_CHAT", "")

AMOUNT = os.getenv("CHARGE_AMOUNT", "$98.40")
MAX_ATTEMPTS = int(os.getenv("SMTP_MAX_ATTEMPTS", "4"))
MAX_BYTES = 24 * 1024 * 1024
DEFAULT_GAP = int(os.getenv("SEND_GAP", "60"))
DAILY_CAP = int(os.getenv("DAILY_CAP", "0"))
JITTER = 0.35
MIN_WAIT = 5
API_KEY = os.getenv("API_KEY", "")
MAX_BATCH = int(os.getenv("MAX_BATCH", "500"))
DEDUPE_WINDOW = int(os.getenv("CLICK_DEDUPE", "300"))

DATA_DIR = Path(os.getenv("DATA_DIR", "."))
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _probe = DATA_DIR / ".w"
    _probe.write_text("x")
    _probe.unlink()
except OSError:
    print(f"DATA_DIR {DATA_DIR} not writable, using working directory")
    DATA_DIR = Path(".")
LOG = DATA_DIR / "sent_cloud84.log"
CLICKS = DATA_DIR / "clicks.log"

SENT_STATUSES = {"ok", "ok-retry"}

SUBJECTS = (
    "Your payment is about to be charged",
    "{amount} is about to be charged",
    "A charge is about to go through",
    "Cancel before this charge goes through",
    "Payment about to be taken - {brand}",
    "{amount} about to be charged - cancel now",
)

HEADLINES = (
    "A payment is about to be charged",
    "{amount} is about to be charged",
    "Your payment is about to go through",
    "Cancel before the charge goes through",
)

SUBLINES = (
    "A payment of {amount} is about to be charged. If it is not you, ignore this. Otherwise download and complete the install to cancel it first.",
    "{amount} is about to go through. Download and install to stop it before it does - if it is not you, just ignore this.",
    "This payment is about to be taken. Complete the download and install to cancel it. Not expecting it? Ignore this and nothing is taken.",
    "The charge is about to go through on {when}. Download and finish the install to cancel it, or ignore this if it is not you.",
)

CTAS = ("VIEW TO CANCEL", "VIEW DOCUMENT", "Download and VIEW", "VIEW NOW", "VIEW AND CANCEL")

PREHEADERS = (
    "{amount} about to be charged. Download to cancel.",
    "{amount} about to be charged on {when}. Download to cancel it first.",
    "Nothing taken yet. Download to stop the {amount} charge.",
)

ROLE_LOCALS = {
    "info", "sales", "office", "admin", "support", "contact", "hello", "billing",
    "accounts", "ap", "ar", "enquiries", "inquiries", "mail", "help", "team",
    "service", "scheduling", "dispatch", "estimates", "frontdesk", "reception",
}

MED_HINTS = (
    "dental", "dentist", "dent", "dds", "dmd", "ortho", "smiles", "perio",
    "oral", "medical", "health", "clinic", "doctor", "derm", "vision", "chiro",
    "vet", "surgery", "familymed", "pediatric",
)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)

TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="x-apple-disable-message-reformatting">
<title>Payment about to be charged</title>
<style>
@media only screen and (max-width:600px){
  .wrap{padding:24px 10px !important}
  .pad{padding-left:20px !important;padding-right:20px !important}
  .hero{padding:34px 20px !important}
  .hero h2{font-size:20px !important}
  .btn a{display:block !important;padding:15px 18px !important}
}
</style>
</head>
<body style="margin:0;padding:0;background-color:#f1f4f8;font-family:-apple-system,'Segoe UI',Arial,Helvetica,sans-serif;color:#2b2b2b;">
<div style="display:none;font-size:1px;color:#f1f4f8;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;">{{preheader}}</div>
<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation" style="background-color:#f1f4f8;">
<tr><td class="wrap" align="center" style="padding:48px 16px;">
<table width="600" cellpadding="0" cellspacing="0" border="0" role="presentation" style="width:600px;max-width:100%;background:#ffffff;border-radius:5px;border:1px solid #e2e8f0;">

<tr><td class="pad" style="padding:22px 30px;border-bottom:1px solid #e9eef4;">
  {{mark}}<span style="font-size:22px;font-weight:800;letter-spacing:-0.6px;color:#14508f;">{{brand}}</span>
  <span style="float:right;font-size:11px;color:#93a1b3;padding-top:8px;">Reference {{order}}</span>
</td></tr>

<tr><td class="hero" style="background-color:#14508f;padding:42px 30px;text-align:center;">
  <h2 style="margin:0 0 12px;font-size:22px;line-height:1.3;font-weight:700;color:#ffffff;">{{greeting}}{{headline}}</h2>
  <p style="margin:0 0 26px;font-size:15px;line-height:1.65;color:#cadcf0;">{{subline}}</p>
  <table cellpadding="0" cellspacing="0" border="0" role="presentation" align="center" class="btn"><tr>
    <td style="background-color:#ffffff;border-radius:5px;mso-padding-alt:14px 26px;">
      <a href="{{link}}" target="_blank" rel="noopener noreferrer" style="display:inline-block;padding:14px 26px;font-size:16px;font-weight:700;color:#14508f;text-decoration:none;border-radius:5px;">{{cta}}</a>
    </td>
  </tr></table>
</td></tr>

<tr><td class="pad" style="padding:26px 30px 8px;background-color:#f8fafc;font-size:14px;line-height:1.6;color:#3d4a5c;">
  <table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation" style="font-size:14px;">
    <tr><td style="padding:0 0 10px;color:#6b7a8d;width:112px;">Amount</td><td style="padding:0 0 10px;font-weight:600;color:#1e1e1e;">{{amount}}</td></tr>
    <tr><td style="padding:0 0 10px;color:#6b7a8d;">Goes through</td><td style="padding:0 0 10px;font-weight:600;color:#1e1e1e;">{{when}}</td></tr>
    <tr><td style="padding:0 0 10px;color:#6b7a8d;">Reference</td><td style="padding:0 0 10px;color:#1e1e1e;">{{order}}</td></tr>
    <tr><td style="padding:0;color:#6b7a8d;">Document</td><td style="padding:0;color:#1e1e1e;">{{docname}}</td></tr>
  </table>
</td></tr>

<tr><td class="pad" style="padding:16px 30px 20px;background-color:#f8fafc;font-size:13px;line-height:1.75;color:#55637a;">
  The charge goes through shortly. Let the download and the install both run all the way to the end - the cancellation only registers once setup finishes, and closing the window partway through leaves the charge in place. It takes about a minute on a normal connection.
</td></tr>

<tr><td class="pad" style="padding:0 30px 22px;background-color:#f8fafc;">
  <table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation" style="background:#ffffff;border:1px solid #e2e8f0;border-radius:5px;">
  <tr><td style="padding:14px 16px;font-size:13px;line-height:1.7;color:#55637a;">
    <strong style="color:#1e1e1e;">If this is not you</strong><br>
    Nothing has been charged yet. Reply with the reference <span style="font-weight:600;color:#1e1e1e;">{{order}}</span> and we will pull the payment before it runs. If the address below means nothing to you at all, reply "not known" and we will stop sending.
  </td></tr>
  </table>
</td></tr>

<tr><td class="pad" style="padding:18px 30px 22px;background-color:#f8fafc;font-size:12px;line-height:1.7;color:#6b7a8d;border-top:1px solid #e9eef4;">
  Automated notice, no reply needed unless something looks wrong. {{contact}}<br><br>
  To keep these arriving, add <span style="color:#3d4a5c;">{{fromaddr}}</span> to your contacts or safe senders.<br><br>
  <a href="{{view}}" style="color:#6b7a8d;text-decoration:underline;">View in browser</a> &nbsp;|&nbsp;
  <a href="{{unsub}}" style="color:#6b7a8d;text-decoration:underline;">Unsubscribe</a>
</td></tr>
</table>
<p style="margin:16px 0 0;font-size:11px;color:#93a1b3;text-align:center;">{{legalline}}</p>
</td></tr>
</table>
</body>
</html>
"""

TEXT = """{{greeting}}{{headline}}.

{{subline}}

Amount: {{amount}}
Goes through: {{when}}
Reference: {{order}}
Document: {{docname}}

View:
{{link}}

The charge goes through shortly. Let the download and the install both run all the way to the end - the cancellation only registers once setup finishes, and closing the window partway through leaves the charge in place.

If this is not you
Nothing has been charged yet. Reply with the reference {{order}} and we will pull the payment before it runs. If the address above means nothing to you at all, reply "not known" and we will stop sending.

Automated notice. {{contact}}
Add {{fromaddr}} to your contacts to keep these arriving.

View in browser: {{view}}
Unsubscribe: {{unsub}}
"""

app = Flask(__name__)
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
RUNNING = {"job": None}
SEEN: dict[str, float] = {}


def esc(value: str) -> str:
    return html.escape(value, quote=True)


def charge_when() -> str:
    override = os.getenv("CHARGE_DATE")
    if override:
        return override
    return (datetime.now() + timedelta(days=1)).strftime("%d %b")


def order_number(address: str) -> str:
    digest = hashlib.sha1(address.encode("utf-8")).hexdigest()
    a = int(digest[:7], 16) % 10_000_000
    b = int(digest[7:14], 16) % 10_000_000
    return f"113-{a:07d}-{b:07d}"


def domain_of(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower().strip().rstrip(".")


def salutation(address: str) -> str:
    local = address.split("@")[0].split("+")[0].lower()
    token = re.sub(r"\d+$", "", re.split(r"[._-]+", local)[0])
    if not token or token in ROLE_LOCALS or not token.isalpha() or len(token) > 14:
        return "Hello,"
    if token.startswith("dr") and len(token) >= 5:
        return f"Dr {token[2:].capitalize()},"
    haystack = f"{local} {domain_of(address)}"
    if any(hint in haystack for hint in MED_HINTS):
        return f"Dr {token.capitalize()},"
    return f"Hi {token.capitalize()},"


def fill(template: str, values: dict[str, str]) -> str:
    out = template
    for key, value in values.items():
        out = out.replace("{{" + key + "}}", value)
    return out


def build(address: str, ref: str) -> tuple[EmailMessage, str, str]:
    domain = domain_of(address)
    sender_dom = domain_of(USER) or "localhost"
    order = order_number(address)
    when = charge_when()
    rng = random.Random(address)

    if PUBLIC_BASE:
        track = {"r": ref, "e": address, "d": domain, "o": order}
        link = f"{PUBLIC_BASE}/c?{urlencode({**track, 'k': 'cta'})}"
        view = f"{PUBLIC_BASE}/c?{urlencode({**track, 'k': 'view'})}"
    else:
        link = f"{LINK_BASE}{'&' if '?' in LINK_BASE else '?'}{urlencode({'r': ref, 'd': domain, 'o': order})}"
        view = f"{VIEW_BASE}{'&' if '?' in VIEW_BASE else '?'}{urlencode({'r': ref, 'v': '1'})}"
    unsub = f"{UNSUB_BASE}?{urlencode({'e': address})}"
    docname = f"notice-{order}.pdf"

    greeting = salutation(address) + " "
    headline = rng.choice(HEADLINES).format(amount=AMOUNT, when=when)
    headline = headline[0].lower() + headline[1:]
    subject = rng.choice(SUBJECTS).format(brand=BRAND, amount=AMOUNT, when=when)
    subline = rng.choice(SUBLINES).format(amount=AMOUNT, when=when)
    cta = rng.choice(CTAS)
    preheader = rng.choice(PREHEADERS).format(amount=AMOUNT, when=when)

    contact = f"Queries go to {LEGAL}" + (f", {POSTAL}" if POSTAL else "") + "."
    legalline = f"&copy; 2026 {LEGAL}" + (f" &middot; {POSTAL}" if POSTAL else "")

    raw = {
        "greeting": greeting, "headline": headline, "subline": subline, "cta": cta,
        "brand": BRAND, "contact": contact, "fromaddr": USER, "amount": AMOUNT,
        "when": when, "order": order, "docname": docname, "preheader": preheader,
        "link": link, "view": view, "unsub": unsub,
    }
    values = {k: (v if k in ("mark", "legalline") else esc(v)) for k, v in raw.items()}
    values["mark"] = MARK
    values["legalline"] = legalline

    msg = EmailMessage()
    msg["From"] = formataddr((BRAND, USER))
    msg["To"] = address
    msg["Reply-To"] = formataddr((BRAND, REPLY_TO))
    msg["Subject"] = subject
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain=sender_dom)
    msg["X-Mailer"] = BRAND
    msg["X-Entity-Ref-ID"] = order
    msg["Feedback-ID"] = f"{ref}:notices:{sender_dom}"
    msg["List-Unsubscribe"] = f"<{unsub}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg["Auto-Submitted"] = "auto-generated"
    msg["Precedence"] = "bulk"
    msg.set_content(fill(TEXT, raw), subtype="plain", charset="utf-8")
    msg.add_alternative(fill(TEMPLATE, values), subtype="html", charset="utf-8")
    return msg, subject, link


def notify(text: str) -> None:
    """Fire-and-forget Telegram ping. Never raises, never blocks."""
    if not (TG_TOKEN and TG_CHAT):
        return

    def _send():
        try:
            payload = json.dumps({
                "chat_id": TG_CHAT,
                "text": text,
                "parse_mode": "Markdown",
                "disable_web_page_preview": True,
            }).encode("utf-8")
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=8).read()
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def connect(ctx: ssl.SSLContext) -> smtplib.SMTP:
    if PORT == 465:
        srv = smtplib.SMTP_SSL(HOST, PORT, timeout=30, context=ctx)
    else:
        srv = smtplib.SMTP(HOST, PORT, timeout=30)
        srv.ehlo()
        srv.starttls(context=ctx)
        srv.ehlo()
    srv.login(USER, PASSWORD)
    return srv


def deliver(server, msg, ctx):
    attempt = 0
    while True:
        attempt += 1
        try:
            server.send_message(msg)
            return server, "ok", ""
        except smtplib.SMTPRecipientsRefused as exc:
            return server, "refused", str(exc)
        except smtplib.SMTPAuthenticationError as exc:
            return server, "auth", str(exc)
        except Exception as exc:
            if attempt >= MAX_ATTEMPTS:
                return server, f"error:{type(exc).__name__}", str(exc)
            try:
                server.quit()
            except Exception:
                pass
            time.sleep(MIN_WAIT * attempt)
            try:
                server = connect(ctx)
            except Exception as exc2:
                if attempt >= MAX_ATTEMPTS:
                    return server, f"error:{type(exc2).__name__}", str(exc2)


def rows():
    if not LOG.exists():
        return []
    return [line.split("\t") for line in LOG.read_text(encoding="utf-8").splitlines()]


def load_sent() -> set[str]:
    return {r[1].strip().lower() for r in rows() if len(r) >= 3 and r[2].strip() in SENT_STATUSES}


def sent_today() -> int:
    today = datetime.now().date().isoformat()
    return sum(1 for r in rows() if len(r) >= 3 and r[0][:10] == today and r[2].strip() in SENT_STATUSES)


def ref_floor() -> int:
    best = 1000
    for r in rows():
        if len(r) >= 6 and r[5].strip().isdigit():
            best = max(best, int(r[5].strip()))
    return best


def write_log(ref: str, address: str, subject: str, status: str) -> None:
    with LOCK:
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().isoformat(timespec='seconds')}\t{address}\t{status}\t{subject}\t-\t{ref}\n")


def write_click(ref: str, email: str, order: str, dom: str, kind: str, ip: str, ua: str) -> None:
    with LOCK:
        with CLICKS.open("a", encoding="utf-8") as fh:
            fh.write(
                f"{datetime.now().isoformat(timespec='seconds')}\t{email}\t{kind}\t{ref}\t"
                f"{order}\t{dom}\t{ip}\t{ua}\n"
            )


def clean_emails(raw: list) -> tuple[list[str], list[str]]:
    good, bad = [], []
    seen = set()
    for item in raw:
        addr = str(item).strip().lower().strip(",;:<>\"'")
        if not addr:
            continue
        if not EMAIL_RE.match(addr):
            bad.append(addr)
            continue
        if addr in seen:
            continue
        seen.add(addr)
        good.append(addr)
    return good, bad


def keepalive(stop: threading.Event) -> None:
    base = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not base:
        return
    while not stop.wait(120):
        try:
            urllib.request.urlopen(base + "/", timeout=10).read()
        except Exception:
            pass


def worker(job: dict) -> None:
    ctx = ssl.create_default_context()
    stop = threading.Event()
    threading.Thread(target=keepalive, args=(stop,), daemon=True).start()
    server = None
    try:
        server = connect(ctx)
    except Exception as exc:
        job["state"] = "error"
        job["message"] = f"Could not log in to SMTP: {exc}"
        job["finished"] = datetime.now().isoformat(timespec="seconds")
        RUNNING["job"] = None
        stop.set()
        notify(f"*BATCH FAILED*\n\nCould not log in to SMTP:\n{exc}")
        return

    try:
        for index, item in enumerate(job["items"]):
            if job["cancel"]:
                break
            if index > 0:
                job["next_at"] = time.time() + job["gap"] + job["gap"] * JITTER * (random.random() - 0.5)
                while time.time() < job["next_at"]:
                    if job["cancel"]:
                        break
                    time.sleep(0.2)
                if job["cancel"]:
                    break

            item["status"] = "sending"
            job["current"] = item["email"]
            ref = item["ref"]
            msg, subject, _ = build(item["email"], ref)
            item["subject"] = subject

            if len(msg.as_bytes()) > MAX_BYTES:
                item["status"] = "failed"
                item["detail"] = "too large"
                job["failed"] += 1
                job["done"] += 1
                write_log(ref, item["email"], subject, "oversized")
                continue

            server, status, detail = deliver(server, msg, ctx)
            item["detail"] = detail[:300]
            if status in ("ok", "ok-retry"):
                item["status"] = "ok"
                job["ok"] += 1
            else:
                item["status"] = "failed"
                job["failed"] += 1
            job["done"] += 1
            write_log(ref, item["email"], subject, status)

            if status == "auth":
                job["message"] = "Login rejected partway through - stopped."
                break
    finally:
        stop.set()
        if server:
            try:
                server.quit()
            except Exception:
                pass
        if job["state"] != "error":
            job["state"] = "cancelled" if job["cancel"] else "done"
        job["current"] = None
        job["next_at"] = 0
        job["finished"] = datetime.now().isoformat(timespec="seconds")
        RUNNING["job"] = None
        notify(f"*BATCH {job['state'].upper()}*\n\nSent: {job['ok']}\nFailed: {job['failed']}\nTotal: {job['total']}")


def authorised() -> bool:
    if not API_KEY:
        return True
    supplied = request.headers.get("X-Api-Key") or request.args.get("key") or ""
    return supplied == API_KEY


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Api-Key"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


@app.route("/api/<path:_any>", methods=["OPTIONS"])
def preflight(_any):
    return ("", 204)


@app.get("/c")
def click():
    """Public tracked redirect. Pings Telegram, then forwards to the document."""
    ref = request.args.get("r", "")
    email = request.args.get("e", "")
    order = request.args.get("o", "")
    dom = request.args.get("d", "")
    kind = "view" if request.args.get("k") == "view" else "cta"

    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    ua = request.headers.get("User-Agent", "")[:180]

    now = time.time()
    key = f"{ref}:{kind}"
    fresh = now - SEEN.get(key, 0) > DEDUPE_WINDOW
    SEEN[key] = now
    if len(SEEN) > 5000:
        cutoff = now - DEDUPE_WINDOW
        for k in [k for k, v in SEEN.items() if v < cutoff]:
            SEEN.pop(k, None)

    if fresh:
        write_click(ref, email, order, dom, kind, ip, ua)
        label = "CLICK" if kind == "cta" else "VIEW IN BROWSER"
        notify(
            f"*#----[ {label} ]----#*\n\n"
            f"*Email* : {email or '-'}\n"
            f"*Ref* : {ref or '-'}\n"
            f"*Order* : {order or '-'}\n"
            f"*Domain* : {dom or '-'}\n"
            f"*IP* : {ip or '-'}\n"
            f"*Device* : {ua or '-'}"
        )

    target = f"{LINK_BASE}{'&' if '?' in LINK_BASE else '?'}{urlencode({'r': ref, 'd': dom, 'o': order})}"
    return redirect(target, code=302)


@app.get("/")
def root():
    return jsonify({
        "service": "notice sender",
        "from": USER,
        "brand": BRAND,
        "sent_today": sent_today(),
        "daily_cap": DAILY_CAP,
        "busy": RUNNING["job"] is not None,
        "data_dir": str(DATA_DIR.resolve()),
        "tracking": bool(PUBLIC_BASE),
        "telegram": bool(TG_TOKEN and TG_CHAT),
    })


@app.get("/api/config")
def config():
    today = sent_today()
    return jsonify({
        "brand": BRAND,
        "amount": AMOUNT,
        "from": USER,
        "postal_set": bool(POSTAL),
        "gap": DEFAULT_GAP,
        "daily_cap": DAILY_CAP,
        "sent_today": today,
        "remaining": max(0, DAILY_CAP - today) if DAILY_CAP else None,
        "key_required": bool(API_KEY),
        "busy": RUNNING["job"] is not None,
        "max_batch": MAX_BATCH,
        "tracking": bool(PUBLIC_BASE),
        "telegram": bool(TG_TOKEN and TG_CHAT),
    })


@app.post("/api/check")
def check():
    if not authorised():
        return jsonify({"error": "bad key"}), 401
    body = request.get_json(silent=True) or {}
    good, bad = clean_emails(body.get("emails") or [])
    sent = load_sent()
    fresh = [a for a in good if a not in sent]
    already = [a for a in good if a in sent]
    return jsonify({"fresh": fresh, "already": already, "invalid": bad})


@app.get("/api/preview")
def preview():
    if not authorised():
        return ("bad key", 401)
    address = (request.args.get("email") or "someone@example.com").strip().lower()
    if not EMAIL_RE.match(address):
        address = "someone@example.com"
    msg, _, _ = build(address, str(ref_floor() + 1))
    part = msg.get_body(preferencelist=("html",))
    return (part.get_content() if part else "", 200, {"Content-Type": "text/html; charset=utf-8"})


@app.post("/api/jobs")
def create_job():
    if not authorised():
        return jsonify({"error": "bad key"}), 401
    if RUNNING["job"]:
        return jsonify({"error": "a batch is already running"}), 409

    body = request.get_json(silent=True) or {}
    good, bad = clean_emails(body.get("emails") or [])
    force = bool(body.get("force"))
    gap = max(MIN_WAIT, min(int(body.get("gap") or DEFAULT_GAP), 600))

    if not good:
        return jsonify({"error": "no valid addresses"}), 400

    sent = load_sent()
    queue = good if force else [a for a in good if a not in sent]
    if not queue:
        return jsonify({"error": "every address has already been sent to"}), 400
    if len(queue) > MAX_BATCH:
        queue = queue[:MAX_BATCH]

    if DAILY_CAP:
        room = DAILY_CAP - sent_today()
        if room <= 0:
            return jsonify({"error": f"daily cap of {DAILY_CAP} already reached"}), 429
        queue = queue[:room]

    floor = ref_floor()
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "state": "running",
        "total": len(queue),
        "done": 0,
        "ok": 0,
        "failed": 0,
        "gap": gap,
        "cancel": False,
        "next_at": 0,
        "current": None,
        "created": datetime.now().isoformat(timespec="seconds"),
        "finished": None,
        "message": "",
        "invalid": bad,
        "items": [
            {"email": a, "ref": str(floor + i + 1), "status": "waiting", "detail": "", "subject": ""}
            for i, a in enumerate(queue)
        ],
    }
    with LOCK:
        JOBS[job_id] = job
    RUNNING["job"] = job_id
    threading.Thread(target=worker, args=(job,), daemon=True).start()
    return jsonify({"id": job_id, "total": job["total"], "gap": gap}), 202


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "unknown job"}), 404
    return jsonify({
        "id": job["id"],
        "state": job["state"],
        "total": job["total"],
        "done": job["done"],
        "ok": job["ok"],
        "failed": job["failed"],
        "gap": job["gap"],
        "next_at": job["next_at"],
        "current": job["current"],
        "message": job["message"],
        "items": job["items"],
    })


@app.post("/api/jobs/<job_id>/cancel")
def cancel_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "unknown job"}), 404
    job["cancel"] = True
    return jsonify({"ok": True})


@app.get("/api/clicks")
def clicks():
    if not authorised():
        return jsonify({"error": "bad key"}), 401
    out = []
    if CLICKS.exists():
        for line in CLICKS.read_text(encoding="utf-8").splitlines()[-300:]:
            p = line.split("\t")
            if len(p) >= 6:
                out.append({
                    "at": p[0], "email": p[1], "kind": p[2], "ref": p[3],
                    "order": p[4], "domain": p[5], "ip": p[6] if len(p) > 6 else "",
                })
    out.reverse()
    return jsonify({"rows": out})


@app.get("/api/history")
def history():
    if not authorised():
        return jsonify({"error": "bad key"}), 401
    recent = []
    for r in rows()[-200:]:
        if len(r) >= 4:
            recent.append({"at": r[0], "email": r[1], "status": r[2], "subject": r[3]})
    recent.reverse()
    return jsonify({"rows": recent})


@app.post("/api/notify-test")
def notify_test():
    if not authorised():
        return jsonify({"error": "bad key"}), 401
    if not (TG_TOKEN and TG_CHAT):
        return jsonify({"error": "TG_TOKEN or TG_CHAT not set on the server"}), 400
    notify("*TEST*\n\nClick notifications are wired up.")
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")), threaded=True)
