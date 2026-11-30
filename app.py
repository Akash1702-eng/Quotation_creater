"""Flask backend for Quotation Studio Pro: 7-day SMTP OTP sessions & Razorpay plan bridge."""

import base64
from collections import OrderedDict
from datetime import timedelta
from email.message import EmailMessage
import hashlib
import hmac
import html
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import smtplib
import socket
import ssl
import threading
import time
from urllib.parse import urlparse
import urllib.request
import urllib.error

from flask import Flask, jsonify, make_response, request, send_file, send_from_directory, session
import pymupdf
from werkzeug.middleware.proxy_fix import ProxyFix

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = Path(__file__).resolve().parent
USERS_DB = BASE_DIR / "studio_users.json"


def load_env_file(env_path: Path) -> None:
    """Populate os.environ from a local .env file without external dependencies."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


load_env_file(BASE_DIR / ".env")

SECRET_KEY = os.environ.get("SECRET_KEY", secrets.token_hex(32))
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
RETURN_URL = os.environ.get("RETURN_URL", "http://127.0.0.1:5000/")
PAYMENT_BRIDGE_URL = os.environ.get("PAYMENT_BRIDGE_URL", "")
PAYMENT_BRIDGE_SECRET = os.environ.get("PAYMENT_BRIDGE_SECRET", SECRET_KEY)

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = re.sub(r"\s+", "", os.environ.get("SMTP_PASSWORD", ""))
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USERNAME).strip()
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
BREVO_SENDER_EMAIL = os.environ.get("BREVO_SENDER_EMAIL", "").strip()
GAS_EMAIL_URL = os.environ.get("GAS_EMAIL_URL", "").strip()
GAS_EMAIL_SECRET = os.environ.get("GAS_EMAIL_SECRET", PAYMENT_BRIDGE_SECRET).strip()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
RESEND_FROM = os.environ.get("RESEND_FROM", "").strip()

_raw_db_url = os.environ.get("DATABASE_URL", "").strip()
if _raw_db_url.startswith("postgres://"):
    _raw_db_url = _raw_db_url.replace("postgres://", "postgresql://", 1)
DATABASE_URL = _raw_db_url

SESSION_DAYS = 7
SESSION_TTL_SECONDS = SESSION_DAYS * 86400
OTP_TTL_SECONDS = 300
OTP_RESEND_COOLDOWN = 30
OTP_MAX_ATTEMPTS = 5
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

PLANS = {
    "trial": {
        "id": "trial",
        "name": "7 Days Free Trial",
        "duration": "7 Days Trial",
        "short_label": "7-Day Trial",
        "amount_rupees": 0,
        "days": 7,
        "badge": "Free Trial · 7 Days",
        "is_trial": True,
        "features": [
            "7 days full platform access (₹0)",
            "All 6 A4 quotation templates",
            "Edit & download existing PDFs",
            "One-time free trial per account",
        ],
    },
    "1m": {
        "id": "1m",
        "name": "1 Month Plan",
        "duration": "1 Month",
        "short_label": "1M Plan",
        "amount_rupees": 299,
        "days": 30,
        "badge": "Monthly · 1 Month",
        "is_trial": False,
        "features": [
            "30 days full studio & PDF editor access",
            "All 6 A4 quotation templates",
            "Live GST & Indian Rupees in words",
            "High-resolution PDF download",
        ],
    },
    "6m": {
        "id": "6m",
        "name": "6 Months Growth",
        "duration": "6 Months",
        "short_label": "6M Plan",
        "amount_rupees": 549,
        "days": 180,
        "badge": "Most Popular · 6 Months",
        "is_trial": False,
        "features": [
            "180 days full studio & PDF editor access",
            "All 6 templates + custom logo upload",
            "7-day persistent login sessions",
            "Auto 2-page layout & print support",
        ],
    },
    "12m": {
        "id": "12m",
        "name": "12 Months Business",
        "duration": "12 Months",
        "short_label": "12M Plan",
        "amount_rupees": 899,
        "days": 365,
        "badge": "Best Value · 12 Months",
        "is_trial": False,
        "features": [
            "365 days uninterrupted access",
            "Unlimited quotations & PDF edits",
            "Custom accent themes & branding",
            "7-day persistent login sessions",
        ],
    },
}

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = SECRET_KEY
app.permanent_session_lifetime = timedelta(days=SESSION_DAYS)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=RETURN_URL.lower().startswith("https://") or bool(os.environ.get("RENDER")),
)

_lock = threading.Lock()
_otp_store: dict[str, dict] = {}
_pending_payments: dict[str, dict] = {}
_pdf_docs: OrderedDict[str, dict] = OrderedDict()
_pg_initialized = False
MAX_PDF_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_PDF_CACHE = 12
WIN_FONTS_DIR = Path("C:/Windows/Fonts")
BUNDLED_FONTS_DIR = BASE_DIR / "fonts"
FONTS_DIR = WIN_FONTS_DIR if (WIN_FONTS_DIR / "arial.ttf").exists() else BUNDLED_FONTS_DIR
FONT_REGULAR_PATH = next(
    (p for p in (WIN_FONTS_DIR / "arial.ttf", BUNDLED_FONTS_DIR / "NotoSans-Regular.ttf") if p.exists()),
    None,
)
FONT_BOLD_PATH = next(
    (p for p in (WIN_FONTS_DIR / "arialbd.ttf", BUNDLED_FONTS_DIR / "NotoSans-Bold.ttf") if p.exists()),
    FONT_REGULAR_PATH,
)
_ARIAL_FONT = pymupdf.Font(fontfile=str(FONT_REGULAR_PATH)) if FONT_REGULAR_PATH else None
_UNICODE_ARCHIVE = pymupdf.Archive(str(FONTS_DIR)) if FONTS_DIR.exists() else None


def _build_unicode_font_css() -> str:
    """Build @font-face CSS supporting Devanagari/Marathi and Latin/INR in PyMuPDF Story."""
    if not FONTS_DIR.exists():
        return ""
    reg = next(
        (
            n
            for n in (
                "NotoSansDevanagari-Regular.ttf",
                "NIRMALA.TTF",
                "mangal.ttf",
                "ARIALUNI.TTF",
                "arial.ttf",
            )
            if (FONTS_DIR / n).exists()
        ),
        "",
    )
    bold = next(
        (
            n
            for n in (
                "NotoSansDevanagari-Bold.ttf",
                "NIRMALAB.TTF",
                "mangalb.ttf",
                "ARIALUNI.TTF",
                "arialbd.ttf",
            )
            if (FONTS_DIR / n).exists()
        ),
        reg,
    )
    latin_reg = next((n for n in ("NotoSans-Regular.ttf", "arial.ttf") if (FONTS_DIR / n).exists()), "")
    latin_bold = next((n for n in ("NotoSans-Bold.ttf", "arialbd.ttf") if (FONTS_DIR / n).exists()), latin_reg)
    rules = []
    if reg:
        rules.append(f"@font-face {{ font-family: 'StudioUnicode'; src: url({reg}); font-weight: normal; }}")
    if bold:
        rules.append(f"@font-face {{ font-family: 'StudioUnicode'; src: url({bold}); font-weight: bold; }}")
    if latin_reg and latin_reg != reg:
        rules.append(
            f"@font-face {{ font-family: 'StudioUnicode'; src: url({latin_reg}); font-weight: normal; unicode-range: U+0000-00FF, U+20B9; }}"
        )
    if latin_bold and latin_bold != bold:
        rules.append(
            f"@font-face {{ font-family: 'StudioUnicode'; src: url({latin_bold}); font-weight: bold; unicode-range: U+0000-00FF, U+20B9; }}"
        )
    return " ".join(rules)


_UNICODE_FONT_CSS = _build_unicode_font_css()


def _seed_pg_from_json(conn) -> None:
    """Seed missing or upgraded plan records from studio_users.json into PostgreSQL once per boot."""
    if not USERS_DB.exists():
        return
    try:
        seed_data = json.loads(USERS_DB.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(seed_data, dict):
        return

    now_int = int(time.time())
    with conn.cursor() as cur:
        cur.execute("SELECT email, data FROM studio_users")
        existing = {}
        for row_email, raw_json in cur.fetchall():
            try:
                existing[row_email] = json.loads(raw_json)
            except Exception:
                existing[row_email] = {}

        for user_email, seed_rec in seed_data.items():
            if not isinstance(seed_rec, dict):
                continue
            pg_rec = existing.get(user_email)
            if not pg_rec:
                cur.execute(
                    """
                    INSERT INTO studio_users (email, data, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (email) DO UPDATE
                    SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at
                    """,
                    (user_email, json.dumps(seed_rec), now_int),
                )
                continue

            seed_plan = seed_rec.get("plan") if isinstance(seed_rec.get("plan"), dict) else {}
            pg_plan = pg_rec.get("plan") if isinstance(pg_rec.get("plan"), dict) else {}
            if int(seed_plan.get("expires_at", 0) or 0) > int(pg_plan.get("expires_at", 0) or 0):
                merged = dict(pg_rec)
                merged["email"] = user_email
                merged["trial_used"] = bool(pg_rec.get("trial_used") or seed_rec.get("trial_used"))
                merged["plan"] = seed_plan
                cur.execute(
                    """
                    INSERT INTO studio_users (email, data, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (email) DO UPDATE
                    SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at
                    """,
                    (user_email, json.dumps(merged), now_int),
                )


def _pg_connect():
    """Open a PostgreSQL connection and ensure the studio_users table exists."""
    global _pg_initialized
    import psycopg2

    conn = psycopg2.connect(DATABASE_URL)
    if not _pg_initialized:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS studio_users (
                    email TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    updated_at BIGINT NOT NULL
                )
                """
            )
        _seed_pg_from_json(conn)
        conn.commit()
        _pg_initialized = True
    return conn


def load_users_db() -> dict:
    """Load persisted user sessions and plan records from PostgreSQL (if configured) or JSON."""
    if DATABASE_URL:
        try:
            with _pg_connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT email, data FROM studio_users")
                out = {}
                for row_email, raw_json in cur.fetchall():
                    try:
                        out[row_email] = json.loads(raw_json)
                    except Exception:
                        continue
                return out
        except Exception as exc:
            logging.warning("PostgreSQL load_users_db failed: %s", exc)
            return {}

    if not USERS_DB.exists():
        return {}
    try:
        data = json.loads(USERS_DB.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_users_db(data: dict) -> None:
    """Persist user records to PostgreSQL (if configured) or atomically to studio_users.json."""
    if DATABASE_URL:
        now_int = int(time.time())
        with _pg_connect() as conn, conn.cursor() as cur:
            for user_email, rec in data.items():
                cur.execute(
                    """
                    INSERT INTO studio_users (email, data, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (email) DO UPDATE
                    SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at
                    """,
                    (user_email, json.dumps(rec), now_int),
                )
        conn.commit()
        return

    tmp = USERS_DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(USERS_DB)


def get_plan_state(email: str) -> tuple[dict | None, dict | None, bool]:
    """Return (active_plan, expired_plan, trial_eligible) for an email."""
    if not email:
        return None, None, True
    db = load_users_db()
    rec = db.get(email) or {}
    plan = rec.get("plan")
    now = time.time()
    has_prior_plan = isinstance(plan, dict) and bool(plan.get("id"))
    trial_eligible = not bool(rec.get("trial_used")) and not has_prior_plan
    if isinstance(plan, dict) and int(plan.get("expires_at", 0)) > now:
        return plan, None, False
    if has_prior_plan:
        return None, plan, trial_eligible
    return None, None, trial_eligible


def get_active_plan(email: str) -> dict | None:
    """Return active subscription plan for email if not expired."""
    active, _, _ = get_plan_state(email)
    return active


def sign_hmac(secret: str, message: str) -> str:
    """Return hex HMAC-SHA256 signature."""
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def resolve_safe_return_url(candidate: str) -> str:
    """Restrict payment return redirects to same-origin local app, *.onrender.com, or configured RETURN_URL."""
    fallback = RETURN_URL or "http://127.0.0.1:5000/"
    if not candidate:
        return fallback
    try:
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        allowed_hosts = {"127.0.0.1", "localhost"}
        configured_host = urlparse(fallback).hostname
        if configured_host:
            allowed_hosts.add(configured_host.lower())
        is_render = parsed.scheme == "https" and host.endswith(".onrender.com")
        if (parsed.scheme in {"http", "https"} and host in allowed_hosts) or is_render:
            return candidate
    except Exception:
        pass
    return fallback


_ORIG_SMTP = smtplib.SMTP
_ORIG_SMTP_SSL = smtplib.SMTP_SSL


def _create_ipv4_first_connection(host: str, port: int, timeout: float, source_address=None):
    """Connect preferring IPv4 addresses so IPv6-less containers avoid false ENETUNREACH."""
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        infos = []
    for af, socktype, proto, _, sa in infos:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not None:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return socket.create_connection((host, port), timeout, source_address)


class _IPv4SMTP(_ORIG_SMTP):
    """smtplib.SMTP preferring IPv4 sockets while keeping hostname intact for TLS."""

    def _get_socket(self, host, port, timeout):
        if timeout is not None and not timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        return _create_ipv4_first_connection(host, port, timeout, self.source_address)


class _IPv4SMTPSSL(_ORIG_SMTP_SSL):
    """smtplib.SMTP_SSL preferring IPv4 sockets while keeping hostname intact for TLS."""

    def _get_socket(self, host, port, timeout):
        if timeout is not None and not timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        sock = _create_ipv4_first_connection(host, port, timeout, self.source_address)
        return self.context.wrap_socket(sock, server_hostname=self._host)


def _send_via_smtp(to_email: str, from_email: str, subject: str, plain_body: str, html_body: str) -> None:
    """Send email via SMTP (STARTTLS 587 or SSL 465) with IPv4-first socket resolution."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_email
    msg["To"] = to_email
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    smtp_cls = _IPv4SMTP if smtplib.SMTP is _ORIG_SMTP else smtplib.SMTP
    smtp_ssl_cls = _IPv4SMTPSSL if smtplib.SMTP_SSL is _ORIG_SMTP_SSL else smtplib.SMTP_SSL

    if SMTP_PORT == 465:
        context = ssl.create_default_context()
        with smtp_ssl_cls(SMTP_HOST, SMTP_PORT, timeout=8, context=context) as server:
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(msg)
    else:
        with smtp_cls(SMTP_HOST, SMTP_PORT, timeout=8) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(msg)


def _send_via_gas(to_email: str, subject: str, text: str, html_body: str) -> None:
    """Send email via Google Apps Script Web App over HTTPS (port 443, uses Gmail)."""
    payload = json.dumps({
        "token": GAS_EMAIL_SECRET,
        "to": to_email,
        "subject": subject,
        "text": text,
        "html": html_body,
        "from_name": "Quotation Studio Pro",
    }).encode("utf-8")
    req = urllib.request.Request(
        GAS_EMAIL_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if resp.status not in (200, 201):
                raise RuntimeError(f"Apps Script HTTP {resp.status}: {raw[:200]}")
            if raw.startswith("{"):
                data = json.loads(raw)
                if not data.get("ok"):
                    raise RuntimeError(data.get("error") or f"Apps Script error: {raw[:200]}")
            elif "ServiceLogin" in raw or "accounts.google.com" in raw:
                raise RuntimeError("Apps Script Web App must allow access to 'Anyone'.")
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Apps Script HTTP {he.code}: {body[:200]}") from he


def _send_via_brevo(to_email: str, from_email: str, subject: str, text: str, html_body: str) -> None:
    """Send email via Brevo HTTPS API (free 300 emails/day, port 443)."""
    sender = BREVO_SENDER_EMAIL or from_email
    payload = json.dumps({
        "sender": {"name": "Quotation Studio Pro", "email": sender},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": text,
        "htmlContent": html_body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=payload,
        headers={
            "api-key": BREVO_API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status not in (200, 201, 202):
                raise RuntimeError(f"Brevo HTTP {resp.status}: {resp.read().decode('utf-8', errors='replace')}")
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Brevo HTTP {he.code}: {body}") from he


def _send_via_resend(to_email: str, from_email: str, subject: str, text: str, html_body: str) -> None:
    """Send email via Resend.com HTTP API over HTTPS (port 443)."""
    sender = RESEND_FROM
    if not sender:
        domain = from_email.split("@")[-1].lower() if "@" in from_email else ""
        free_domains = {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com"}
        sender = "onboarding@resend.dev" if (not domain or domain in free_domains) else from_email
    payload = json.dumps({
        "from": f"Quotation Studio Pro <{sender}>",
        "to": [to_email],
        "subject": subject,
        "text": text,
        "html": html_body,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"Resend HTTP {resp.status}: {resp.read().decode('utf-8', errors='replace')}")
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Resend HTTP {he.code}: {body}") from he


def send_otp_email(to_email: str, otp_code: str) -> None:
    """Send a 6-digit OTP email via HTTPS email APIs (port 443) or SMTP."""
    sender_email = SMTP_FROM or SMTP_USERNAME or "noreply@quotation-studio.com"
    subject = f"Quotation Studio Pro — Verification OTP: {otp_code}"
    plain_body = (
        f"Your Quotation Studio Pro verification code is: {otp_code}\n\n"
        f"This code expires in {OTP_TTL_SECONDS // 60} minutes.\n"
        "If you did not request this code, please ignore this email."
    )
    html_body = (
        f'<div style="font-family:Inter,Arial,sans-serif;max-width:480px;margin:0 auto;padding:24px;'
        f'border:1px solid #e2e8f0;border-radius:12px;background:#ffffff">'
        f'<h2 style="margin:0 0 8px;color:#0f172a;font-size:20px">Quotation Studio Pro</h2>'
        f'<p style="margin:0 0 16px;color:#475569;font-size:14px">Use the one-time verification code below to sign in for 7 days:</p>'
        f'<div style="font-size:30px;font-weight:700;letter-spacing:8px;text-align:center;padding:16px 20px;'
        f'background:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;color:#0f172a;margin:16px 0">{otp_code}</div>'
        f'<p style="margin:0;color:#64748b;font-size:12px">This OTP is valid for {OTP_TTL_SECONDS // 60} minutes. Do not share it with anyone.</p>'
        f'</div>'
    )

    https_providers = []
    if GAS_EMAIL_URL:
        https_providers.append(("Google Apps Script", lambda: _send_via_gas(to_email, subject, plain_body, html_body)))
    if BREVO_API_KEY:
        https_providers.append(("Brevo API", lambda: _send_via_brevo(to_email, sender_email, subject, plain_body, html_body)))
    if RESEND_API_KEY:
        https_providers.append(("Resend API", lambda: _send_via_resend(to_email, sender_email, subject, plain_body, html_body)))

    smtp_providers = []
    if SMTP_HOST and SMTP_USERNAME and SMTP_PASSWORD:
        smtp_providers.append(("SMTP", lambda: _send_via_smtp(to_email, sender_email, subject, plain_body, html_body)))

    is_cloud = bool(os.environ.get("RENDER") or os.environ.get("VERCEL") or os.environ.get("DYNO"))
    providers = (https_providers + smtp_providers) if (is_cloud or https_providers) else (smtp_providers + https_providers)
    if not providers:
        raise RuntimeError("No email provider configured. Set GAS_EMAIL_URL, BREVO_API_KEY, RESEND_API_KEY, or SMTP_* env vars.")

    errors = []
    for name, send_fn in providers:
        try:
            send_fn()
            return
        except Exception as exc:
            logging.warning("Email transport %s failed: %s", name, exc)
            errors.append((name, exc))

    last_name, last_err = errors[-1]
    if is_cloud and not https_providers and last_name == "SMTP" and (
        (isinstance(last_err, OSError) and getattr(last_err, "errno", None) in (101, 110, 111, 113))
        or "unreachable" in str(last_err).lower()
        or "timed out" in str(last_err).lower()
    ):
        raise RuntimeError(
            f"Render Free blocks SMTP ports 465/587 ({last_err}). "
            "Add BREVO_API_KEY or GAS_EMAIL_URL in Render Environment Variables to send OTP emails over HTTPS."
        ) from last_err
    raise RuntimeError("; ".join(f"{n}: {e}" for n, e in errors)) from last_err


@app.get("/healthz")
def healthz():
    """Lightweight health check endpoint for Render."""
    return jsonify({"ok": True})


@app.get("/")
@app.get("/payment")
def index():
    """Serve the single-page Quotation Studio application across / and /payment."""
    resp = make_response(send_from_directory(BASE_DIR, "index.html"))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/auth/status")
def auth_status():
    """Return 7-day verified session state, active subscription plan, and plan catalog."""
    now = int(time.time())
    verified = session.get("verified_email")
    sess_exp = int(session.get("session_expires_at", 0) or 0)

    if verified and sess_exp > now:
        with _lock:
            plan, expired_plan, trial_eligible = get_plan_state(verified)
        return jsonify({
            "authenticated": True,
            "email": verified,
            "session_expires_at": sess_exp,
            "has_active_plan": bool(plan),
            "plan": plan,
            "expired_plan": expired_plan,
            "trial_eligible": trial_eligible,
            "plans": list(PLANS.values()),
            "razorpay_enabled": bool(RAZORPAY_KEY_ID and PAYMENT_BRIDGE_URL),
        })

    if verified:
        session.clear()

    return jsonify({
        "authenticated": False,
        "email": "",
        "session_expires_at": 0,
        "has_active_plan": False,
        "plan": None,
        "expired_plan": None,
        "trial_eligible": True,
        "plans": list(PLANS.values()),
        "razorpay_enabled": bool(RAZORPAY_KEY_ID and (RAZORPAY_KEY_SECRET or PAYMENT_BRIDGE_URL)),
    })


@app.post("/api/send-otp")
def api_send_otp():
    """Generate and email a 6-digit OTP via Gmail SMTP."""
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().lower()
    if not EMAIL_RE.match(email):
        return jsonify({"ok": False, "error": "Please enter a valid email address."}), 400

    now = time.time()
    with _lock:
        existing = _otp_store.get(email)
        if existing and now < existing["resend_at"]:
            wait = int(existing["resend_at"] - now) + 1
            return jsonify({"ok": False, "error": f"Please wait {wait}s before requesting another OTP."}), 429

        otp_code = f"{secrets.randbelow(900000) + 100000}"
        _otp_store[email] = {
            "otp_hash": sign_hmac(SECRET_KEY, f"{email}:{otp_code}"),
            "expires_at": now + OTP_TTL_SECONDS,
            "resend_at": now + OTP_RESEND_COOLDOWN,
            "attempts": 0,
        }

    try:
        send_otp_email(email, otp_code)
    except Exception as exc:
        with _lock:
            _otp_store.pop(email, None)
        return jsonify({"ok": False, "error": f"Could not send OTP email: {exc}"}), 502

    return jsonify({"ok": True, "expires_in": OTP_TTL_SECONDS, "resend_in": OTP_RESEND_COOLDOWN})


@app.post("/api/verify-otp")
def api_verify_otp():
    """Verify 6-digit OTP, persist 7-day user session, and return active plan status."""
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().lower()
    code = re.sub(r"\D", "", str(payload.get("otp", "")))

    if not EMAIL_RE.match(email) or len(code) != 6:
        return jsonify({"ok": False, "error": "Enter a valid email and 6-digit OTP."}), 400

    now = time.time()
    now_int = int(now)
    session_expires_at = now_int + SESSION_TTL_SECONDS

    with _lock:
        entry = _otp_store.get(email)
        if not entry:
            return jsonify({"ok": False, "error": "No active OTP found. Please request a new code."}), 400
        if now > entry["expires_at"]:
            _otp_store.pop(email, None)
            return jsonify({"ok": False, "error": "OTP expired. Please request a new code."}), 400

        expected = entry["otp_hash"]
        submitted = sign_hmac(SECRET_KEY, f"{email}:{code}")
        if not hmac.compare_digest(expected, submitted):
            entry["attempts"] += 1
            remaining = OTP_MAX_ATTEMPTS - entry["attempts"]
            if remaining <= 0:
                _otp_store.pop(email, None)
                return jsonify({"ok": False, "error": "Too many wrong attempts. Please request a new OTP."}), 400
            return jsonify({"ok": False, "error": f"Invalid OTP code. {remaining} attempts remaining."}), 400

        _otp_store.pop(email, None)

        db = load_users_db()
        user_rec = db.get(email) or {}
        user_rec["email"] = email
        user_rec["last_login_at"] = now_int
        user_rec["session_expires_at"] = session_expires_at
        db[email] = user_rec
        save_users_db(db)
        plan, expired_plan, trial_eligible = get_plan_state(email)

    session.permanent = True
    session["verified_email"] = email
    session["login_at"] = now_int
    session["session_expires_at"] = session_expires_at

    return jsonify({
        "ok": True,
        "email": email,
        "session_expires_at": session_expires_at,
        "has_active_plan": bool(plan),
        "plan": plan,
        "expired_plan": expired_plan,
        "trial_eligible": trial_eligible,
    })


@app.post("/api/logout")
def api_logout():
    """Clear current verified session cookie."""
    session.clear()
    return jsonify({"ok": True})


@app.post("/api/plan/activate-trial")
def api_activate_trial():
    """Activate the one-time 7-day free trial for an authenticated user without prior plan."""
    verified_email = session.get("verified_email")
    if not verified_email or int(session.get("session_expires_at", 0) or 0) <= time.time():
        return jsonify({"ok": False, "error": "Email verification required before starting free trial."}), 401

    now_int = int(time.time())
    trial_spec = PLANS["trial"]
    with _lock:
        db = load_users_db()
        rec = db.get(verified_email) or {"email": verified_email}
        existing_plan = rec.get("plan")
        has_prior_plan = isinstance(existing_plan, dict) and bool(existing_plan.get("id"))
        if rec.get("trial_used") or has_prior_plan:
            return jsonify({
                "ok": False,
                "error": "Your 7-day free trial has already been used or expired. Please complete payment for a plan to continue.",
            }), 403

        activated_plan = {
            "id": trial_spec["id"],
            "name": trial_spec["name"],
            "duration": trial_spec["duration"],
            "short_label": trial_spec["short_label"],
            "amount_rupees": 0,
            "payment_id": "FREE-TRIAL",
            "order_id": "",
            "tx_ref": f"TRIAL-{secrets.token_hex(4).upper()}",
            "activated_at": now_int,
            "expires_at": now_int + trial_spec["days"] * 86400,
            "is_trial": True,
        }
        rec["trial_used"] = True
        rec["trial_activated_at"] = now_int
        rec["plan"] = activated_plan
        db[verified_email] = rec
        save_users_db(db)

    return jsonify({
        "ok": True,
        "plan": activated_plan,
        "expired_plan": None,
        "trial_eligible": False,
    })


def _create_razorpay_order(amount_paise: int, currency: str, tx_ref: str, qno: str) -> str:
    """Create a Razorpay Orders API order over HTTPS so UPI Intent/QR works reliably."""
    auth_raw = f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode("utf-8")
    auth_b64 = base64.b64encode(auth_raw).decode("ascii")
    payload = json.dumps({
        "amount": amount_paise,
        "currency": currency,
        "receipt": tx_ref,
        "notes": {"quotation_no": qno, "tx_ref": tx_ref},
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders",
        data=payload,
        headers={
            "Authorization": f"Basic {auth_b64}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            decoded = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="replace")
        try:
            err_msg = json.loads(err_body).get("error", {}).get("description") or err_body
        except Exception:
            err_msg = err_body or f"HTTP {he.code}"
        raise RuntimeError(f"Razorpay order creation failed: {err_msg}") from he
    if not isinstance(decoded, dict) or not decoded.get("id"):
        raise RuntimeError("Razorpay Orders API did not return an order ID.")
    return str(decoded["id"])


def _activate_paid_plan(
    verified_email: str,
    plan_id: str,
    payment_id: str,
    order_id: str,
    tx_ref: str,
    now_int: int,
) -> dict:
    """Persist an activated subscription plan for an authenticated email."""
    plan_spec = PLANS[plan_id]
    activated_plan = {
        "id": plan_spec["id"],
        "name": plan_spec["name"],
        "duration": plan_spec["duration"],
        "short_label": plan_spec["short_label"],
        "amount_rupees": plan_spec["amount_rupees"],
        "payment_id": payment_id,
        "order_id": order_id,
        "tx_ref": tx_ref,
        "activated_at": now_int,
        "expires_at": now_int + plan_spec["days"] * 86400,
        "is_trial": False,
    }
    db = load_users_db()
    rec = db.get(verified_email) or {"email": verified_email}
    rec["trial_used"] = True
    rec["plan"] = activated_plan
    db[verified_email] = rec
    save_users_db(db)
    return activated_plan


@app.post("/api/payment/initiate")
def api_payment_initiate():
    """Initiate payment via direct Razorpay Orders API (when secret configured) or signed bridge."""
    verified_email = session.get("verified_email")
    if not verified_email or int(session.get("session_expires_at", 0) or 0) <= time.time():
        return jsonify({"ok": False, "error": "Email verification required before initiating payment."}), 401
    use_direct = bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET)
    use_bridge = bool(RAZORPAY_KEY_ID and PAYMENT_BRIDGE_URL and PAYMENT_BRIDGE_SECRET)
    if not (use_direct or use_bridge):
        return jsonify({"ok": False, "error": "Razorpay payment gateway is not configured on the server."}), 500

    data = request.get_json(silent=True) or {}
    plan_id = str(data.get("plan_id", "")).strip().lower()
    if plan_id == "1y":
        plan_id = "12m"
    plan = PLANS.get(plan_id)
    if not plan or int(plan.get("amount_rupees", 0)) <= 0:
        return jsonify({"ok": False, "error": "Please select a valid paid subscription plan."}), 400

    amount_rupees = float(plan["amount_rupees"])
    currency = "INR"
    qno = f"PLAN-{plan_id.upper()}"
    customer_name = str(data.get("customer_name", "")).strip()[:100] or verified_email.split("@")[0]

    amount_paise = int(round(amount_rupees * 100))
    if amount_paise < 100:
        return jsonify({"ok": False, "error": "Minimum payment amount is ₹1.00."}), 400

    customer_email = str(data.get("customer_email", verified_email)).strip()[:120] or verified_email
    customer_phone = re.sub(r"[^\d+]", "", str(data.get("customer_phone", "")))[:16]
    safe_return = resolve_safe_return_url(str(data.get("return_url", "")))

    tx_ref = f"QTX-{secrets.token_hex(6).upper()}"
    ts = str(int(time.time()))

    if use_direct:
        try:
            order_id = _create_razorpay_order(amount_paise, currency, tx_ref, qno)
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

        with _lock:
            _pending_payments[tx_ref] = {
                "plan_id": plan_id,
                "amount_paise": amount_paise,
                "currency": currency,
                "qno": qno,
                "order_id": order_id,
                "email": verified_email,
                "return_url": safe_return,
                "created_at": int(ts),
                "status": "pending",
            }
        return jsonify({
            "ok": True,
            "mode": "direct",
            "order": {
                "key": RAZORPAY_KEY_ID,
                "amount": amount_paise,
                "currency": currency,
                "order_id": order_id,
                "name": "Quotation Studio Pro",
                "description": f"{plan['name']} ({tx_ref})",
                "tx_ref": tx_ref,
                "prefill": {
                    "name": customer_name,
                    "email": customer_email,
                    "contact": customer_phone,
                },
            },
        })

    canonical = f"{tx_ref}|{amount_paise}|{currency}|{qno}|{safe_return}|{ts}"
    bridge_sig = sign_hmac(PAYMENT_BRIDGE_SECRET, canonical)

    with _lock:
        _pending_payments[tx_ref] = {
            "plan_id": plan_id,
            "amount_paise": amount_paise,
            "currency": currency,
            "qno": qno,
            "email": verified_email,
            "return_url": safe_return,
            "created_at": int(ts),
            "status": "pending",
        }

    return jsonify({
        "ok": True,
        "mode": "bridge",
        "bridge_url": PAYMENT_BRIDGE_URL,
        "fields": {
            "tx_ref": tx_ref,
            "amount_paise": str(amount_paise),
            "currency": currency,
            "qno": qno,
            "customer_name": customer_name,
            "customer_email": customer_email,
            "customer_phone": customer_phone,
            "return_url": safe_return,
            "razorpay_key_id": RAZORPAY_KEY_ID,
            "ts": ts,
            "bridge_sig": bridge_sig,
        },
    })


@app.post("/api/payment/verify-direct")
def api_payment_verify_direct():
    """Verify Razorpay Checkout signature returned from direct Orders API payment."""
    verified_email = session.get("verified_email")
    if not verified_email or int(session.get("session_expires_at", 0) or 0) <= time.time():
        return jsonify({"ok": False, "error": "Session not authenticated."}), 401
    if not RAZORPAY_KEY_SECRET:
        return jsonify({"ok": False, "error": "Direct Razorpay verification is not configured."}), 500

    data = request.get_json(silent=True) or {}
    tx_ref = str(data.get("tx_ref", "")).strip()
    payment_id = str(data.get("razorpay_payment_id", "")).strip()
    order_id = str(data.get("razorpay_order_id", "")).strip()
    signature = str(data.get("razorpay_signature", "")).strip()

    if not (tx_ref and payment_id and order_id and signature):
        return jsonify({"ok": False, "error": "Incomplete Razorpay verification payload."}), 400

    expected_sig = sign_hmac(RAZORPAY_KEY_SECRET, f"{order_id}|{payment_id}")
    if not hmac.compare_digest(expected_sig, signature):
        return jsonify({"ok": False, "error": "Invalid Razorpay payment signature."}), 403

    now_int = int(time.time())
    with _lock:
        pending = _pending_payments.get(tx_ref)
        if not pending or pending.get("email") != verified_email:
            return jsonify({"ok": False, "error": "Unknown or mismatched payment session."}), 404
        if pending.get("order_id") != order_id:
            return jsonify({"ok": False, "error": "Order ID mismatch."}), 400
        if pending.get("status") == "paid":
            active, _, _ = get_plan_state(verified_email)
            return jsonify({"ok": True, "plan": active, "payment": {"status": "paid", "payment_id": payment_id, "order_id": order_id}})

        plan_id = str(pending.get("plan_id", ""))
        if plan_id not in PLANS:
            return jsonify({"ok": False, "error": "Invalid subscription plan."}), 400
        pending["status"] = "paid"
        pending["payment_id"] = payment_id
        activated_plan = _activate_paid_plan(verified_email, plan_id, payment_id, order_id, tx_ref, now_int)

    return jsonify({
        "ok": True,
        "payment": {"status": "paid", "tx_ref": tx_ref, "payment_id": payment_id, "order_id": order_id},
        "plan": activated_plan,
        "expired_plan": None,
        "trial_eligible": False,
    })


@app.post("/api/payment/confirm")
def api_payment_confirm():
    """Verify HMAC-signed payment redirect parameters and activate subscription plan if applicable."""
    verified_email = session.get("verified_email")
    if not verified_email:
        return jsonify({"ok": False, "error": "Session not authenticated."}), 401

    data = request.get_json(silent=True) or {}
    status = str(data.get("status", "")).strip().lower()
    tx_ref = str(data.get("tx_ref", "")).strip()
    amount_paise = str(data.get("amount_paise", "")).strip()
    currency = str(data.get("currency", "")).strip().upper()
    qno = str(data.get("qno", "")).strip()
    payment_id = str(data.get("payment_id", "")).strip()
    order_id = str(data.get("order_id", "")).strip()
    ts = str(data.get("ts", "")).strip()
    bridge_sig = str(data.get("bridge_sig", "")).strip()
    err_msg = str(data.get("error", "")).strip()

    if not (status and tx_ref and ts and bridge_sig):
        return jsonify({"ok": False, "error": "Incomplete payment bridge response."}), 400

    try:
        if abs(time.time() - int(ts)) > 3600:
            return jsonify({"ok": False, "error": "Payment callback expired."}), 400
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid callback timestamp."}), 400

    canonical = f"{status}|{tx_ref}|{amount_paise}|{currency}|{qno}|{payment_id}|{order_id}|{ts}"
    expected_sig = sign_hmac(PAYMENT_BRIDGE_SECRET, canonical)
    if not hmac.compare_digest(expected_sig, bridge_sig):
        return jsonify({"ok": False, "error": "Invalid payment bridge signature."}), 403

    activated_plan = None
    now_int = int(time.time())

    with _lock:
        pending = _pending_payments.get(tx_ref)
        if pending:
            if str(pending["amount_paise"]) != amount_paise:
                return jsonify({"ok": False, "error": "Returned amount mismatch."}), 400
            pending["status"] = status
            pending["payment_id"] = payment_id
            pending["order_id"] = order_id

        plan_id = ""
        if pending and pending.get("plan_id"):
            plan_id = pending["plan_id"]
        elif qno.startswith("PLAN-"):
            plan_id = qno[5:].lower()
        if plan_id == "1y":
            plan_id = "12m"

        if status == "paid" and plan_id in PLANS and int(PLANS[plan_id].get("amount_rupees", 0)) > 0:
            plan_spec = PLANS[plan_id]
            if int(amount_paise or 0) != plan_spec["amount_rupees"] * 100:
                return jsonify({"ok": False, "error": "Plan payment amount mismatch."}), 400

            activated_plan = _activate_paid_plan(verified_email, plan_id, payment_id, order_id, tx_ref, now_int)

    return jsonify({
        "ok": True,
        "payment": {
            "status": status,
            "tx_ref": tx_ref,
            "amount_paise": int(amount_paise or 0),
            "currency": currency,
            "qno": qno,
            "payment_id": payment_id,
            "order_id": order_id,
            "verified_at": int(ts),
            "error": err_msg,
        },
        "plan": activated_plan,
        "expired_plan": None if activated_plan else get_plan_state(verified_email)[1],
        "trial_eligible": False if activated_plan else get_plan_state(verified_email)[2],
    })


def _int_color_to_hex(color_int: int) -> str:
    """Convert PyMuPDF 24-bit integer RGB color to #rrggbb hex string."""
    val = int(color_int or 0) & 0xFFFFFF
    return f"#{val:06x}"


def _hex_to_rgb_float(hex_str: str) -> tuple[float, float, float]:
    """Convert #rrggbb hex string to 0..1 RGB float tuple."""
    clean = str(hex_str or "#000000").strip().lstrip("#")
    if len(clean) == 3:
        clean = "".join(c * 2 for c in clean)
    if len(clean) != 6:
        return (0.0, 0.0, 0.0)
    try:
        r = int(clean[0:2], 16) / 255.0
        g = int(clean[2:4], 16) / 255.0
        b = int(clean[4:6], 16) / 255.0
        return (r, g, b)
    except ValueError:
        return (0.0, 0.0, 0.0)


def _needs_complex_shaping(text: str) -> bool:
    """Return True if text uses Indic/Marathi/non-Latin scripts or glyphs missing from Arial."""
    for ch in text:
        if ch in "\n\r\t ":
            continue
        code = ord(ch)
        if 0x0590 <= code <= 0x0FFF or 0x1CD0 <= code <= 0x1CFF or 0xA8E0 <= code <= 0xA8FF:
            return True
        if _ARIAL_FONT is not None and _ARIAL_FONT.has_glyph(code) == 0:
            return True
    return False


def _insert_styled_text(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    text: str,
    size: float,
    rgb: tuple[float, float, float],
    is_bold: bool,
    regular_font: str,
    bold_font: str,
    origin_y: float | None = None,
    single_line: bool = False,
) -> None:
    """Insert PDF text with HarfBuzz shaping for Marathi/Devanagari or Arial for Latin/INR."""
    if _UNICODE_ARCHIVE and _UNICODE_FONT_CSS and _needs_complex_shaping(text):
        escaped = html.escape(text).replace("\n", "<br>")
        hex_col = f"#{int(round(rgb[0] * 255)):02x}{int(round(rgb[1] * 255)):02x}{int(round(rgb[2] * 255)):02x}"
        if single_line and origin_y is not None:
            top_y = max(2.0, min(rect.y0, origin_y - size * 0.90))
            box = pymupdf.Rect(
                rect.x0,
                top_y,
                max(rect.x1 + 160.0, page.rect.width - 15.0),
                min(page.rect.height - 5.0, max(rect.y1 + 8.0, top_y + size * 2.5)),
            )
        else:
            box = rect
        markup = (
            f"<div style=\"margin:0;padding:0;font-family:'StudioUnicode','Nirmala UI','Mangal',Arial,sans-serif;"
            f"font-size:{size:.2f}pt;font-weight:{700 if is_bold else 400};line-height:1.15;color:{hex_col};\">{escaped}</div>"
        )
        page.insert_htmlbox(box, markup, css=_UNICODE_FONT_CSS, archive=_UNICODE_ARCHIVE, scale_low=0.5)
        return

    fname = bold_font if is_bold else regular_font
    if single_line and origin_y is not None:
        page.insert_text((rect.x0, origin_y), text, fontname=fname, fontsize=size, color=rgb)
    else:
        page.insert_textbox(rect, text, fontname=fname, fontsize=size, color=rgb)


def _sample_bg_hex(pix: pymupdf.Pixmap, x0: float, y0: float, x1: float, y1: float, scale: float) -> str:
    """Sample background color at the outer edge of a text bbox on the rendered pixmap."""
    try:
        px = min(max(0, int(round(x0 * scale)) - 2), max(0, pix.width - 1))
        py = min(max(0, int(round(y0 * scale)) - 1), max(0, pix.height - 1))
        rgb = pix.pixel(px, py)
        return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
    except Exception:
        return "#ffffff"


def _split_line_segments(line: dict) -> list[dict]:
    """Split a PDF text line into separate editable segments across wide horizontal gaps."""
    spans = [s for s in line.get("spans", []) if str(s.get("text", "")).strip()]
    if not spans:
        return []

    segments: list[list[dict]] = [[spans[0]]]
    for sp in spans[1:]:
        prev = segments[-1][-1]
        gap = float(sp["bbox"][0]) - float(prev["bbox"][2])
        threshold = max(18.0, float(prev.get("size", 11.0)) * 1.4)
        if gap > threshold:
            segments.append([sp])
        else:
            segments[-1].append(sp)

    out = []
    for seg in segments:
        text_parts = []
        for idx, sp in enumerate(seg):
            txt = str(sp.get("text", ""))
            if idx > 0 and float(sp["bbox"][0]) - float(seg[idx - 1]["bbox"][2]) > float(sp.get("size", 10.0)) * 0.22:
                if not (text_parts and text_parts[-1].endswith(" ")) and not txt.startswith(" "):
                    text_parts.append(" ")
            text_parts.append(txt)
        merged_text = "".join(text_parts).strip()
        if not merged_text:
            continue
        x0 = min(float(s["bbox"][0]) for s in seg)
        y0 = min(float(s["bbox"][1]) for s in seg)
        x1 = max(float(s["bbox"][2]) for s in seg)
        y1 = max(float(s["bbox"][3]) for s in seg)
        primary = max(seg, key=lambda s: len(str(s.get("text", ""))))
        flags = int(primary.get("flags", 0))
        font_name = str(primary.get("font", "")).lower()
        is_bold = bool(flags & 16) or ("bold" in font_name) or ("black" in font_name)
        out.append({
            "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "origin_y": round(float(primary.get("origin", (x0, y1))[1]), 2),
            "text": merged_text,
            "size": round(float(primary.get("size", 11.0)), 2),
            "color": _int_color_to_hex(int(primary.get("color", 0))),
            "bold": is_bold,
        })
    return out


def _require_subscribed_session():
    """Verify user has an active 7-day login session and active subscription plan."""
    verified_email = session.get("verified_email")
    if not verified_email or int(session.get("session_expires_at", 0) or 0) <= time.time():
        return None, (jsonify({"ok": False, "error": "Please sign in with Email OTP first."}), 401)
    if not get_active_plan(verified_email):
        return None, (jsonify({"ok": False, "error": "Active subscription required to edit PDFs."}), 403)
    return verified_email, None


@app.post("/api/pdf/upload")
def api_pdf_upload():
    """Parse an uploaded PDF into crisp page previews and editable text blocks."""
    verified_email, err_resp = _require_subscribed_session()
    if err_resp:
        return err_resp

    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"ok": False, "error": "Please select a PDF file to upload."}), 400

    raw_bytes = uploaded.read(MAX_PDF_UPLOAD_BYTES + 1)
    if len(raw_bytes) > MAX_PDF_UPLOAD_BYTES:
        return jsonify({"ok": False, "error": "PDF file exceeds the 20 MB limit."}), 400
    if not raw_bytes.lstrip().startswith(b"%PDF"):
        return jsonify({"ok": False, "error": "Invalid PDF file format."}), 400

    try:
        pdf = pymupdf.open(stream=raw_bytes, filetype="pdf")
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Could not read PDF: {exc}"}), 400

    if pdf.page_count == 0:
        pdf.close()
        return jsonify({"ok": False, "error": "The uploaded PDF has no pages."}), 400
    if pdf.page_count > 25:
        pdf.close()
        return jsonify({"ok": False, "error": "PDF has too many pages (maximum 25 pages supported)."}), 400

    dpi = 144
    scale = dpi / 72.0
    pages_payload = []
    block_seq = 1

    try:
        for page_idx in range(pdf.page_count):
            page = pdf[page_idx]
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            img_b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")

            text_blocks = []
            text_dict = page.get_text("dict")
            for blk in text_dict.get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for line in blk.get("lines", []):
                    for seg in _split_line_segments(line):
                        x0, y0, x1, y1 = seg["bbox"]
                        seg["id"] = f"b{block_seq}"
                        seg["page_idx"] = page_idx
                        seg["bg_color"] = _sample_bg_hex(pix, x0, y0, x1, y1, scale)
                        text_blocks.append(seg)
                        block_seq += 1

            pages_payload.append({
                "index": page_idx,
                "width": round(float(page.rect.width), 2),
                "height": round(float(page.rect.height), 2),
                "image": f"data:image/png;base64,{img_b64}",
                "blocks": text_blocks,
            })
    finally:
        pdf.close()

    doc_id = f"pdf_{secrets.token_hex(8)}"
    safe_name = Path(uploaded.filename).name
    with _lock:
        _pdf_docs[doc_id] = {
            "email": verified_email,
            "filename": safe_name,
            "bytes": raw_bytes,
            "created_at": time.time(),
        }
        _pdf_docs.move_to_end(doc_id)
        while len(_pdf_docs) > MAX_PDF_CACHE:
            _pdf_docs.popitem(last=False)

    return jsonify({
        "ok": True,
        "doc_id": doc_id,
        "filename": safe_name,
        "page_count": len(pages_payload),
        "pages": pages_payload,
    })


@app.post("/api/pdf/export")
def api_pdf_export():
    """Apply in-place redactions, text replacements, and new text boxes to the uploaded PDF."""
    verified_email, err_resp = _require_subscribed_session()
    if err_resp:
        return err_resp

    data = request.get_json(silent=True) or {}
    doc_id = str(data.get("doc_id", "")).strip()
    if not doc_id:
        return jsonify({"ok": False, "error": "Missing uploaded PDF reference."}), 400

    with _lock:
        rec = _pdf_docs.get(doc_id)
        if not rec or rec.get("email") != verified_email:
            return jsonify({"ok": False, "error": "PDF session expired. Please re-upload your PDF file."}), 404
        raw_bytes = rec["bytes"]
        orig_filename = rec["filename"]

    edits = data.get("edits") if isinstance(data.get("edits"), list) else []
    additions = data.get("additions") if isinstance(data.get("additions"), list) else []

    edits_by_page: dict[int, list[dict]] = {}
    for item in edits:
        if not isinstance(item, dict):
            continue
        p_idx = int(item.get("page_idx", 0))
        edits_by_page.setdefault(p_idx, []).append(item)

    adds_by_page: dict[int, list[dict]] = {}
    for item in additions:
        if not isinstance(item, dict):
            continue
        p_idx = int(item.get("page_idx", 0))
        adds_by_page.setdefault(p_idx, []).append(item)

    pdf = pymupdf.open(stream=raw_bytes, filetype="pdf")
    try:
        for page_idx in range(pdf.page_count):
            page = pdf[page_idx]
            page_edits = edits_by_page.get(page_idx, [])
            page_adds = adds_by_page.get(page_idx, [])

            if not page_edits and not page_adds:
                continue

            redacted_any = False
            for ed in page_edits:
                bbox = ed.get("bbox")
                if not isinstance(bbox, list) or len(bbox) != 4:
                    continue
                rect = pymupdf.Rect(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
                if rect.is_empty:
                    continue
                page.add_redact_annot(rect, fill=None)
                redacted_any = True

            if redacted_any:
                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_NONE,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                )

            regular_font = "helv"
            bold_font = "hebo"
            if FONT_REGULAR_PATH and FONT_REGULAR_PATH.exists():
                page.insert_font(fontname="ur", fontfile=str(FONT_REGULAR_PATH))
                regular_font = "ur"
            if FONT_BOLD_PATH and FONT_BOLD_PATH.exists():
                page.insert_font(fontname="ub", fontfile=str(FONT_BOLD_PATH))
                bold_font = "ub"
            else:
                bold_font = regular_font

            for ed in page_edits:
                new_text = str(ed.get("text", "")).replace("\r\n", "\n").rstrip("\n")
                if not new_text.strip():
                    continue
                bbox = ed.get("bbox") or [40, 40, 200, 60]
                x0, y0, x1, y1 = [float(v) for v in bbox]
                origin_y = float(ed.get("origin_y", y0 + 10))
                size = max(5.0, min(96.0, float(ed.get("size", 11.0))))
                rgb = _hex_to_rgb_float(str(ed.get("color", "#000000")))
                is_single = "\n" not in new_text
                edit_rect = (
                    pymupdf.Rect(x0, y0, x1, y1)
                    if is_single
                    else pymupdf.Rect(x0, y0, max(x1 + 40, page.rect.width - 20), page.rect.height - 15)
                )
                _insert_styled_text(
                    page,
                    edit_rect,
                    new_text,
                    size,
                    rgb,
                    bool(ed.get("bold")),
                    regular_font,
                    bold_font,
                    origin_y=origin_y,
                    single_line=is_single,
                )

            for add in page_adds:
                x = float(add.get("x", 40))
                y = float(add.get("y", 40))
                w = max(40.0, float(add.get("width", 180)))
                h = max(20.0, float(add.get("height", 28)))
                text = str(add.get("text", "")).replace("\r\n", "\n")
                size = max(6.0, min(96.0, float(add.get("size", 13.0))))
                rgb = _hex_to_rgb_float(str(add.get("color", "#111827")))

                rect = pymupdf.Rect(x, y, min(page.rect.width - 4, x + w), min(page.rect.height - 4, y + h))
                if add.get("whiteout"):
                    bg_rgb = _hex_to_rgb_float(str(add.get("bg_color", "#ffffff")))
                    page.draw_rect(rect, color=None, fill=bg_rgb)
                if text.strip():
                    lines_est = text.count("\n") + 2
                    text_rect = pymupdf.Rect(
                        rect.x0 + 2,
                        rect.y0 + 1,
                        max(rect.x1, rect.x0 + 60),
                        min(page.rect.height - 4, max(rect.y1 + 4, rect.y0 + size * 2.1 * lines_est)),
                    )
                    _insert_styled_text(
                        page,
                        text_rect,
                        text,
                        size,
                        rgb,
                        bool(add.get("bold")),
                        regular_font,
                        bold_font,
                    )

        out_bytes = pdf.tobytes(garbage=3, deflate=True)
    finally:
        pdf.close()

    stem = Path(orig_filename).stem or "document"
    dl_name = f"modified_{re.sub(r'[^\w.-]+', '_', stem)}.pdf"
    return send_file(
        io.BytesIO(out_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=dl_name,
    )


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )
