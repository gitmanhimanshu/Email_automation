"""Settings for the hosted server, all from environment variables."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

# The one Google OAuth app that every user signs into. Unlike the local server,
# users never bring their own client ID here.
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()

# Public HTTPS origin of this server. Must match the redirect URI registered in
# Google Cloud Console, and is what users paste into Claude as the connector URL.
def _base_url():
    explicit = os.getenv("PUBLIC_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")

    # Railway/Render inject the public domain, so a deploy works before anyone
    # has wired up PUBLIC_BASE_URL by hand.
    for var in ("RAILWAY_PUBLIC_DOMAIN", "RENDER_EXTERNAL_HOSTNAME"):
        domain = os.getenv(var, "").strip()
        if domain:
            return f"https://{domain}".rstrip("/")

    return "http://localhost:8000"


BASE_URL = _base_url()
REDIRECT_PATH = "/auth/callback"

HOST = os.getenv("HOST", "0.0.0.0")
# Hosts assign the port at runtime; never hardcode it in the Dockerfile CMD.
PORT = int(os.getenv("PORT", "8000"))

# /api/stats and /admin/api serve CORS `*`: they authenticate via an explicit
# Authorization header (no cookies), so origin allowlisting adds no security
# and was one more env var to get wrong. No FRONTEND_ORIGIN needed.

# Set DATABASE_URL (Neon, Supabase, Railway PG) and Postgres is used. Leave it
# unset and it falls back to SQLite, so local dev needs no database running.
#
# Postgres is what you want in production: no volume to mount, nothing lost on
# redeploy, and backups you did not have to build.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "data/app.db"))

# gmail.send is a *sensitive* scope. gmail.readonly/compose/modify are
# *restricted*, which would drag this app into an annual paid CASA security
# assessment. Never widen this list past send.
SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gmail.send",
]

# Per-user guardrails. Gmail's own ceiling for a free account is roughly 500/day;
# staying well under it protects the user's account reputation.
MAX_PER_BATCH = 25
# Free tier: 10 emails/day. Pro tier: 100 emails/day (resets at UTC midnight).
FREE_DAILY_SEND_LIMIT = int(os.getenv("FREE_DAILY_SEND_LIMIT", os.getenv("DAILY_SEND_LIMIT", "10")))
PRO_DAILY_SEND_LIMIT = int(os.getenv("PRO_DAILY_SEND_LIMIT", "100"))
DAILY_SEND_LIMIT = FREE_DAILY_SEND_LIMIT
DEFAULT_DELAY_SECONDS = int(os.getenv("EMAIL_DELAY", "5"))

# Outreach goal loop: when the user asks to "apply to jobs" without saying how
# many, the assistant keeps finding + sending until this many go out.
DEFAULT_OUTREACH_TARGET = int(os.getenv("DEFAULT_OUTREACH_TARGET", "5"))
MAX_OUTREACH_TARGET = max(PRO_DAILY_SEND_LIMIT, FREE_DAILY_SEND_LIMIT)  # a goal can never exceed the biggest daily cap

# --- Autopilot (cron-driven outreach) ---------------------------------------
# Off unless the operator turns it on, AND each user must switch it on for their
# own account. Sends happen from the user's own Gmail, within their plan's daily
# limit, to addresses a company published for hiring.
AUTOPILOT_ENABLED = os.getenv("AUTOPILOT_ENABLED", "false").strip().lower() in ("1", "true", "yes")
AUTOPILOT_MIN_TARGET = 5            # a run never aims below this (unless the plan quota is lower)
AUTOPILOT_MAX_TARGET = 10           # nor above this, per user per UTC day
AUTOPILOT_CONCURRENCY = int(os.getenv("AUTOPILOT_CONCURRENCY", "3"))          # users processed at once
AUTOPILOT_RUN_BUDGET_S = int(os.getenv("AUTOPILOT_RUN_BUDGET_S", "1200"))     # per user, per run
AUTOPILOT_DELAY_SECONDS = int(os.getenv("AUTOPILOT_DELAY_SECONDS", "30"))     # pause between sends
AUTOPILOT_CRAWL_WAVE = int(os.getenv("AUTOPILOT_CRAWL_WAVE", "4"))            # companies crawled at once
AUTOPILOT_MAX_COMPANIES = int(os.getenv("AUTOPILOT_MAX_COMPANIES", "60"))     # candidates tried per run
AUTOPILOT_JOB_MAX_AGE_DAYS = int(os.getenv("AUTOPILOT_JOB_MAX_AGE_DAYS", "30"))
AUTOPILOT_DOMAIN_COOLDOWN_DAYS = int(os.getenv("AUTOPILOT_DOMAIN_COOLDOWN_DAYS", "90"))

OUTREACH_GOAL_TTL_SECONDS = 24 * 3600

# Free tier daily limit
FREE_EMAIL_LIMIT = FREE_DAILY_SEND_LIMIT


def daily_limit_for(plan: str | None) -> int:
    """Return the daily email send cap for a billing plan ('free' -> 10, 'pro' -> 100)."""
    return PRO_DAILY_SEND_LIMIT if (plan or "").strip().lower() == "pro" else FREE_DAILY_SEND_LIMIT

# Razorpay (Pro plan checkout). The secret stays on the server; only the key id
# (public by design) is ever sent to the browser. Leave unset to disable payments.
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
# The price is decided here, never by the browser. Amount is in the smallest
# currency unit (paise for INR); Razorpay's minimum is 100.
PRO_PRICE_PAISE = int(os.getenv("PRO_PRICE_PAISE", "29900"))
PRO_CURRENCY = os.getenv("PRO_CURRENCY", "INR").strip().upper() or "INR"
PRO_PERIOD_DAYS = int(os.getenv("PRO_PERIOD_DAYS", "30"))


# Set in Razorpay Dashboard -> Settings -> Webhooks (any string you choose).
# Different from the API key secret. Unset = the webhook endpoint refuses calls.
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()


def payments_enabled() -> bool:
    return bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET)


# Who's using Setu. The role decides what link rides along with each email and
# what the tools call it — the machinery underneath is identical.
ROLES = {
    "job_seeker": {
        "label": "Job seeker",
        "link_label": "Resume",
        "link_hint": "your resume — a public Google Drive, Dropbox, or personal site URL",
        "link_required": True,
    },
    "recruiter": {
        "label": "Recruiter",
        "link_label": "Job description",
        "link_hint": "the job posting or careers page you're hiring for",
        "link_required": False,
    },
    "professional": {
        "label": "Professional",
        "link_label": "Portfolio",
        "link_hint": "your portfolio, website, or LinkedIn — optional",
        "link_required": False,
    },
}

DEFAULT_ROLE = "job_seeker"

# Where a user goes to do the things a chat cannot do — upload an actual file,
# manage saved resumes. Tools point people here instead of failing quietly.
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "https://setu.mimanasa.online/dashboard")

# Uploaded files. They live in Postgres for now, so the ceilings are deliberately
# tight — a resume is a few hundred KB, and anything much larger is either the
# wrong file or an attempt to fill the database.
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", str(5 * 1024 * 1024)))
MAX_FILES_PER_USER = int(os.getenv("MAX_FILES_PER_USER", "10"))
MAX_STORAGE_PER_USER = int(os.getenv("MAX_STORAGE_PER_USER", str(20 * 1024 * 1024)))

# Documents only. HTML and SVG are excluded on purpose: they execute script when
# served, and these files are served from our own domain.
ALLOWED_FILE_TYPES = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}

# Admin panel login. Both must be set or every /admin/api route answers 503 —
# there is no default password, so an unconfigured deploy has no admin door.
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip().lower()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

# Off by default: sends go out to whatever address the model supplies.
#
# Set VERIFY_HR_EMAILS=true to require, before every send, that the domain has MX
# records and that the caller cited a real page URL for the address. That blocks
# addresses a model guessed from a naming pattern, which bounce — and bounces are
# what get a Gmail account's sending reputation downgraded. Worth turning on if
# bounce rates start hurting deliverability.
VERIFY_HR_EMAILS = os.getenv("VERIFY_HR_EMAILS", "false").strip().lower() == "true"

# Persistent OAuth JWT signing key so tokens survive container restarts and
# multi-worker deployments instead of failing with invalid_token after sleep.
def _jwt_signing_key():
    explicit = os.getenv("JWT_SIGNING_KEY", "").strip()
    if explicit:
        return explicit
    if GOOGLE_CLIENT_SECRET or GOOGLE_CLIENT_ID:
        import hashlib
        seed = f"setu-jwt-v1:{GOOGLE_CLIENT_ID}:{GOOGLE_CLIENT_SECRET}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return None


JWT_SIGNING_KEY = _jwt_signing_key()

# Stateless Streamable HTTP avoids 404 "Session not found" errors when Render
# sleeps/restarts or clients reconnect across cold starts. Set
# SETU_STATEFUL_MCP=1 only if you explicitly want in-memory stateful sessions.
STATELESS_HTTP = os.getenv("SETU_STATEFUL_MCP", "0").strip().lower() not in ("1", "true", "yes")


def missing_settings():
    missing = []
    if not GOOGLE_CLIENT_ID:
        missing.append("GOOGLE_CLIENT_ID")
    if not GOOGLE_CLIENT_SECRET:
        missing.append("GOOGLE_CLIENT_SECRET")
    if os.getenv("ENV") == "production" and BASE_URL.startswith("http://"):
        # OAuth over plaintext in production would leak tokens, and MCP clients
        # refuse the connector anyway.
        missing.append("PUBLIC_BASE_URL (must be https:// in production)")
    return missing
