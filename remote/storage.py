"""Per-user state: resume link and send history.

Runs on Postgres (set DATABASE_URL - Neon, Supabase, Railway PG) or on SQLite
(the default, so local dev needs no database at all). Same API either way.

Stores no Google tokens in its own tables. The OAuth proxy keeps its session
state (including upstream tokens) in oauth_kv, encrypted by oauth_store.py.
"""
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import config

# `id` is the only real dialect split; everything else is portable SQL.
SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS users (
    google_sub   TEXT PRIMARY KEY,
    email        TEXT NOT NULL,
    name         TEXT,
    role         TEXT,
    link         TEXT,
    linkedin_url TEXT,
    github_url   TEXT,
    reason_for_job_change TEXT,
    extra_data   TEXT,
    plan         TEXT NOT NULL DEFAULT 'free',
    subscribed_at        TEXT,
    subscription_ends_at TEXT,
    metadata     TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sends (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    google_sub     TEXT NOT NULL,
    to_email       TEXT NOT NULL,
    company        TEXT,
    subject        TEXT,
    source_url     TEXT,
    message_id     TEXT,
    thread_id      TEXT,
    rfc_message_id TEXT,
    in_reply_to    TEXT,
    parent_send_id INTEGER,
    is_followup    INTEGER NOT NULL DEFAULT 0,
    success        INTEGER NOT NULL,
    error          TEXT,
    sent_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sends_user ON sends (google_sub, sent_at);
CREATE INDEX IF NOT EXISTS idx_sends_target ON sends (google_sub, to_email);

CREATE TABLE IF NOT EXISTS visitors (
    ip           TEXT PRIMARY KEY,
    country      TEXT,
    region       TEXT,
    city         TEXT,
    org          TEXT,
    user_agent   TEXT,
    path         TEXT,
    visit_count  INTEGER NOT NULL DEFAULT 1,
    played_video INTEGER NOT NULL DEFAULT 0,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visitors_last_seen ON visitors (last_seen);

CREATE TABLE IF NOT EXISTS links (
    google_sub  TEXT NOT NULL,
    name        TEXT NOT NULL,
    url         TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (google_sub, name)
);

CREATE TABLE IF NOT EXISTS files (
    id           TEXT PRIMARY KEY,
    google_sub   TEXT NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size         INTEGER NOT NULL,
    data         BLOB NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_user ON files (google_sub, created_at);

CREATE TABLE IF NOT EXISTS oauth_kv (
    collection  TEXT NOT NULL,
    kv_key      TEXT NOT NULL,
    value_json  TEXT NOT NULL,
    expires_at  REAL,
    PRIMARY KEY (collection, kv_key)
);
CREATE INDEX IF NOT EXISTS idx_oauth_kv_exp ON oauth_kv (expires_at);
"""

SCHEMA_POSTGRES = """
CREATE TABLE IF NOT EXISTS users (
    google_sub   TEXT PRIMARY KEY,
    email        TEXT NOT NULL,
    name         TEXT,
    role         TEXT,
    link         TEXT,
    linkedin_url TEXT,
    github_url   TEXT,
    reason_for_job_change TEXT,
    extra_data   TEXT,
    plan         TEXT NOT NULL DEFAULT 'free',
    subscribed_at        TEXT,
    subscription_ends_at TEXT,
    metadata     TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sends (
    id             BIGSERIAL PRIMARY KEY,
    google_sub     TEXT NOT NULL,
    to_email       TEXT NOT NULL,
    company        TEXT,
    subject        TEXT,
    source_url     TEXT,
    message_id     TEXT,
    thread_id      TEXT,
    rfc_message_id TEXT,
    in_reply_to    TEXT,
    parent_send_id INTEGER,
    is_followup    INTEGER NOT NULL DEFAULT 0,
    success        INTEGER NOT NULL,
    error          TEXT,
    sent_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sends_user ON sends (google_sub, sent_at);
CREATE INDEX IF NOT EXISTS idx_sends_target ON sends (google_sub, to_email);

CREATE TABLE IF NOT EXISTS visitors (
    ip           TEXT PRIMARY KEY,
    country      TEXT,
    region       TEXT,
    city         TEXT,
    org          TEXT,
    user_agent   TEXT,
    path         TEXT,
    visit_count  INTEGER NOT NULL DEFAULT 1,
    played_video INTEGER NOT NULL DEFAULT 0,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visitors_last_seen ON visitors (last_seen);

CREATE TABLE IF NOT EXISTS links (
    google_sub  TEXT NOT NULL,
    name        TEXT NOT NULL,
    url         TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (google_sub, name)
);

-- Files live in the database for now, which is fine at this size: a resume is
-- a couple of hundred KB and Neon's free tier holds thousands. When that stops
-- being true, only save_file/read_file below need to change -- everything else
-- addresses a file by id through them.
CREATE TABLE IF NOT EXISTS files (
    id           TEXT PRIMARY KEY,
    google_sub   TEXT NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size         INTEGER NOT NULL,
    data         BYTEA NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_user ON files (google_sub, created_at);

CREATE TABLE IF NOT EXISTS oauth_kv (
    collection  TEXT NOT NULL,
    kv_key      TEXT NOT NULL,
    value_json  TEXT NOT NULL,
    expires_at  DOUBLE PRECISION,
    PRIMARY KEY (collection, kv_key)
);
CREATE INDEX IF NOT EXISTS idx_oauth_kv_exp ON oauth_kv (expires_at);
"""


def using_postgres():
    return bool(config.DATABASE_URL)


def backend():
    return "postgres" if using_postgres() else "sqlite"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sql(query):
    """Queries are written with ? and rewritten for Postgres, which wants %s."""
    return query.replace("?", "%s") if using_postgres() else query


@contextmanager
def _db():
    if using_postgres():
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(
            config.DATABASE_URL,
            row_factory=dict_row,
            connect_timeout=10,
        )
    else:
        config.DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(config.DATABASE_PATH, timeout=15.0)
        conn.row_factory = sqlite3.Row

    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _rows(conn, query, params=()):
    cur = conn.execute(_sql(query), params)
    return [dict(r) for r in cur.fetchall()]


def _one(conn, query, params=()):
    rows = _rows(conn, query, params)
    return rows[0] if rows else None


# Columns added after the first release. CREATE TABLE IF NOT EXISTS won't add
# them to a database that already exists, so they're applied separately.
MIGRATIONS = [
    ("users", "role", "TEXT"),
    ("users", "link", "TEXT"),
    ("users", "linkedin_url", "TEXT"),
    ("users", "github_url", "TEXT"),
    ("users", "reason_for_job_change", "TEXT"),
    ("users", "extra_data", "TEXT"),
    ("users", "default_link_name", "TEXT"),
    ("users", "plan", "TEXT NOT NULL DEFAULT 'free'"),
    ("users", "subscribed_at", "TEXT"),
    ("users", "subscription_ends_at", "TEXT"),
    ("users", "metadata", "TEXT"),
    # Link-open tracking: the appended link is served as /r/{track_id}, and
    # opens are counted on the send row itself.
    ("sends", "track_id", "TEXT"),
    ("sends", "tracked_link", "TEXT"),
    ("sends", "link_name", "TEXT"),
    ("sends", "open_count", "INTEGER NOT NULL DEFAULT 0"),
    ("sends", "first_opened_at", "TEXT"),
    ("sends", "last_opened_at", "TEXT"),
    # Same-thread follow-up tracking: Gmail threadId + RFC 5322 Message-ID chain.
    ("sends", "thread_id", "TEXT"),
    ("sends", "rfc_message_id", "TEXT"),
    ("sends", "in_reply_to", "TEXT"),
    ("sends", "parent_send_id", "INTEGER"),
    ("sends", "is_followup", "INTEGER NOT NULL DEFAULT 0"),
    # What a saved link actually is ("backend work - Postgres, Go, queues"), so
    # the assistant can match one to a job description instead of guessing from
    # a bare name like "resume2".
    ("links", "description", "TEXT"),
    ("visitors", "played_video", "INTEGER NOT NULL DEFAULT 0"),
]


def init():
    with _db() as conn:
        schema = SCHEMA_POSTGRES if using_postgres() else SCHEMA_SQLITE
        if using_postgres():
            # psycopg has no executescript; it accepts multiple statements
            # in one execute() instead.
            conn.execute(schema)
        else:
            conn.executescript(schema)

        for table, column, decl in MIGRATIONS:
            _add_column(conn, table, column, decl)
            
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sends_track ON sends (track_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sends_thread ON sends (google_sub, thread_id)")

        _migrate_resume_link(conn)
        _migrate_default_link(conn)


def _columns(conn, table):
    if using_postgres():
        rows = _rows(
            conn,
            "SELECT column_name AS name FROM information_schema.columns WHERE table_name = ?",
            (table,),
        )
    else:
        rows = [dict(r) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    return {r["name"] for r in rows}


def _add_column(conn, table, column, decl):
    if column in _columns(conn, table):
        return
    # SQLite rejects a non-constant default on ALTER; both accept this form.
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate_resume_link(conn):
    """Carry old resume_link values into the role-agnostic `link` column.

    resume_link predates recruiters and professionals, for whom the attached URL
    isn't a resume at all. Existing rows keep their value and are tagged as job
    seekers, which is what they were.
    """
    existing = _columns(conn, "users")
    if "resume_link" not in existing:
        return

    conn.execute("UPDATE users SET link = resume_link WHERE link IS NULL AND resume_link IS NOT NULL")
    conn.execute("UPDATE users SET role = 'job_seeker' WHERE role IS NULL AND resume_link IS NOT NULL")


def _migrate_default_link(conn):
    existing_users = _columns(conn, "users")
    if "default_link_name" not in existing_users:
        return
    rows = _rows(conn, "SELECT google_sub, link FROM users WHERE link IS NOT NULL AND default_link_name IS NULL")
    for row in rows:
        sub = row["google_sub"]
        url = row["link"]
        now = _now()
        conn.execute(
            _sql(
                """
                INSERT INTO links (google_sub, name, url, created_at, updated_at)
                VALUES (?, 'default', ?, ?, ?)
                ON CONFLICT DO NOTHING
                """
            ),
            (sub, url, now, now)
        )
        conn.execute(
            _sql("UPDATE users SET default_link_name = 'default' WHERE google_sub = ?"),
            (sub,)
        )

def upsert_user(google_sub, email, name=None):
    with _db() as conn:
        conn.execute(
            _sql(
                """
                INSERT INTO users (google_sub, email, name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (google_sub) DO UPDATE SET
                    email = EXCLUDED.email,
                    name = COALESCE(EXCLUDED.name, users.name),
                    updated_at = EXCLUDED.updated_at
                """
            ),
            (google_sub, email, name, _now(), _now()),
        )


def get_user(google_sub):
    with _db() as conn:
        row = _one(conn, "SELECT * FROM users WHERE google_sub = ?", (google_sub,))
    if row:
        raw_meta = row.get("metadata")
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                row["metadata"] = json.loads(raw_meta)
            except Exception:
                row["metadata"] = {}
        elif not isinstance(raw_meta, dict):
            row["metadata"] = {}
        _apply_plan_expiry(row)
    return row


def _apply_plan_expiry(row):
    """A paid plan with an end date that has passed is treated as Free.

    A Pro row with no end date (set by hand by an admin) stays Pro. The stored
    row is left alone; only what callers see changes, so renewing just extends
    the date.
    """
    ends = row.get("subscription_ends_at")
    if (row.get("plan") or "free").strip().lower() == "free" or not ends:
        return
    try:
        end_dt = datetime.fromisoformat(str(ends).replace("Z", "+00:00"))
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return
    if end_dt <= datetime.now(timezone.utc):
        row["plan"] = "free"


def set_user_metadata(google_sub, metadata, merge=True):
    """Save key-value profile information (city, expected_ctc, notice_period, etc.)."""
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a dictionary / key-value object")

    with _db() as conn:
        current = {}
        if merge:
            row = _one(conn, "SELECT metadata FROM users WHERE google_sub = ?", (google_sub,))
            if row and row.get("metadata"):
                raw = row["metadata"]
                if isinstance(raw, str) and raw.strip():
                    try:
                        current = json.loads(raw)
                    except Exception:
                        current = {}
                elif isinstance(raw, dict):
                    current = raw
        current.update(metadata)
        json_str = json.dumps(current, ensure_ascii=False)
        conn.execute(
            _sql("UPDATE users SET metadata = ?, updated_at = ? WHERE google_sub = ?"),
            (json_str, _now(), google_sub),
        )
        return current


def get_user_metadata(google_sub):
    user = get_user(google_sub)
    return (user.get("metadata") or {}) if user else {}


def update_user_profile(google_sub, **fields):
    """Update arbitrary profile columns for a user.

    Recognised keys: linkedin_url, github_url, reason_for_job_change, extra_data.
    """
    import json
    allowed = {"linkedin_url", "github_url", "reason_for_job_change", "extra_data"}
    to_update = {k: v for k, v in fields.items() if k in allowed}
    if not to_update:
        return
    if "extra_data" in to_update:
        val = to_update["extra_data"]
        if isinstance(val, (dict, list)):
            to_update["extra_data"] = json.dumps(val)
        elif val is not None and not isinstance(val, str):
            to_update["extra_data"] = json.dumps(val)

    set_clauses = [f"{col} = ?" for col in to_update.keys()]
    set_clauses.append("updated_at = ?")
    params = list(to_update.values()) + [_now(), google_sub]

    with _db() as conn:
        conn.execute(
            _sql(f"UPDATE users SET {', '.join(set_clauses)} WHERE google_sub = ?"),
            params,
        )

# --- Saved Links ---

def save_named_link(google_sub, name, url, make_default=False, description=None):
    with _db() as conn:
        now = _now()
        conn.execute(
            _sql(
                """
                INSERT INTO links (google_sub, name, url, description, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (google_sub, name) DO UPDATE SET
                    url = EXCLUDED.url,
                    -- keep an existing description when the caller omits one,
                    -- so re-uploading a file doesn't wipe what it's for
                    description = COALESCE(EXCLUDED.description, links.description),
                    updated_at = EXCLUDED.updated_at
                """
            ),
            (google_sub, name, url, description, now, now),
        )
        if make_default:
            conn.execute(
                _sql("UPDATE users SET link = ?, default_link_name = ?, updated_at = ? WHERE google_sub = ?"),
                (url, name, now, google_sub)
            )

def get_named_link(google_sub, name):
    with _db() as conn:
        row = _one(
            conn,
            "SELECT url FROM links WHERE google_sub = ? AND name = ?",
            (google_sub, name),
        )
    return row["url"] if row else None


def list_links(google_sub):
    with _db() as conn:
        user = _one(conn, "SELECT default_link_name FROM users WHERE google_sub = ?", (google_sub,)) or {}
        default = user.get("default_link_name")
        rows = _rows(
            conn,
            "SELECT name, url, description FROM links WHERE google_sub = ? ORDER BY updated_at DESC",
            (google_sub,),
        )
        return [
            {
                "name": r["name"],
                "url": r["url"],
                "description": r.get("description"),
                "is_default": r["name"] == default,
            }
            for r in rows
        ]

def delete_named_link(google_sub, name):
    """Remove a named link and repoint the default if needed."""
    with _db() as conn:
        user = _one(
            conn,
            "SELECT default_link_name FROM users WHERE google_sub = ?",
            (google_sub,),
        ) or {}
        conn.execute(
            _sql("DELETE FROM links WHERE google_sub = ? AND name = ?"),
            (google_sub, name),
        )
        if user.get("default_link_name") != name:
            return

        replacement = _one(
            conn,
            """
            SELECT name, url
              FROM links
             WHERE google_sub = ?
             ORDER BY updated_at DESC, name
             LIMIT 1
            """,
            (google_sub,),
        )
        if replacement:
            conn.execute(
                _sql(
                    """
                    UPDATE users
                       SET link = ?, default_link_name = ?, updated_at = ?
                     WHERE google_sub = ?
                    """
                ),
                (replacement["url"], replacement["name"], _now(), google_sub),
            )
        else:
            conn.execute(
                _sql(
                    """
                    UPDATE users
                       SET link = NULL, default_link_name = NULL, updated_at = ?
                     WHERE google_sub = ?
                    """
                ),
                (_now(), google_sub),
            )

def set_default_link(google_sub, name):
    with _db() as conn:
        row = _one(
            conn,
            "SELECT url FROM links WHERE google_sub = ? AND name = ?",
            (google_sub, name),
        )
        if not row:
            return False
        conn.execute(
            _sql(
                """
                UPDATE users
                   SET link = ?, default_link_name = ?, updated_at = ?
                 WHERE google_sub = ?
                """
            ),
            (row["url"], name, _now(), google_sub),
        )
    return True

# --- Link-open tracking ---

def lookup_tracked(track_id):
    """(url, sent_at) for a tracking id, or (None, None). Counts nothing.

    Separate from count_open so the redirect can always fire while the caller
    decides whether the hit was a human worth counting.
    """
    if not track_id:
        return None, None
    with _db() as conn:
        row = _one(
            conn,
            "SELECT tracked_link, sent_at FROM sends WHERE track_id = ?",
            (track_id,),
        )
    if not row or not row.get("tracked_link"):
        return None, None
    return row["tracked_link"], row.get("sent_at")


def count_open(track_id):
    """Record one genuine open of a tracked link."""
    now = _now()
    with _db() as conn:
        conn.execute(
            _sql(
                """
                UPDATE sends
                   SET open_count = open_count + 1,
                       first_opened_at = COALESCE(first_opened_at, ?),
                       last_opened_at = ?
                 WHERE track_id = ?
                """
            ),
            (now, now, track_id),
        )


def visitor_exists(ip):
    """Whether this IP is already in the table — i.e. logging it grows nothing."""
    with _db() as conn:
        return _one(conn, "SELECT 1 AS x FROM visitors WHERE ip = ?", (ip,)) is not None


def visitor_needs_geo(ip):
    """True when we have no location for this IP yet.

    The geolocation call is keyed on this rather than on 'first visit today',
    so a returning visitor never burns another lookup against ip-api's quota.
    """
    with _db() as conn:
        row = _one(conn, "SELECT country FROM visitors WHERE ip = ?", (ip,))
    return bool(row) and not row.get("country")

def set_role(google_sub, role):
    with _db() as conn:
        conn.execute(
            _sql("UPDATE users SET role = ?, updated_at = ? WHERE google_sub = ?"),
            (role, _now(), google_sub),
        )

def set_plan(google_sub, plan, subscribed_at=None, subscription_ends_at=None):
    """Set the billing plan. Called by whatever records a payment — there is no
    payment processor wired up yet, so today this is an admin action."""
    with _db() as conn:
        conn.execute(
            _sql(
                """
                UPDATE users
                   SET plan = ?, subscribed_at = ?, subscription_ends_at = ?, updated_at = ?
                 WHERE google_sub = ?
                """
            ),
            (plan, subscribed_at, subscription_ends_at, _now(), google_sub),
        )

def total_sent(google_sub):
    """Lifetime successful sends — what the free-plan allowance is counted against."""
    with _db() as conn:
        row = _one(
            conn,
            "SELECT COUNT(*) AS n FROM sends WHERE google_sub = ? AND success = 1",
            (google_sub,),
        )
    return row["n"] if row else 0

def lifetime_stats(google_sub):
    """Lifetime aggregates across all sends for the user (dashboard totals)."""
    with _db() as conn:
        row = _one(
            conn,
            """
            SELECT
                SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS total_failed,
                SUM(CASE WHEN success = 1 THEN open_count ELSE 0 END) AS total_opens,
                SUM(CASE WHEN success = 1 AND open_count > 0 THEN 1 ELSE 0 END) AS opened_sends
            FROM sends
            WHERE google_sub = ?
            """,
            (google_sub,)
        )
        companies = _one(
            conn,
            """
            SELECT COUNT(DISTINCT company) AS n
            FROM sends
            WHERE google_sub = ? AND success = 1 AND company IS NOT NULL AND TRIM(company) != ''
            """,
            (google_sub,)
        )
    return {
        "total_failed": (row["total_failed"] or 0) if row else 0,
        "total_opens": (row["total_opens"] or 0) if row else 0,
        "opened_sends": (row["opened_sends"] or 0) if row else 0,
        "companies_reached": companies["n"] if companies else 0,
    }

def record_sends(google_sub, results):
    now = _now()
    rows = [
        (
            google_sub,
            r.get("to"),
            r.get("company"),
            r.get("subject"),
            r.get("source_url"),
            r.get("message_id"),
            r.get("thread_id"),
            r.get("rfc_message_id"),
            r.get("in_reply_to"),
            r.get("parent_send_id"),
            1 if r.get("is_followup") else 0,
            1 if r.get("success") else 0,
            r.get("error"),
            r.get("track_id"),
            r.get("tracked_link"),
            r.get("link_name"),
            now,
        )
        for r in results
    ]
    with _db() as conn:
        query = _sql(
            """
            INSERT INTO sends
                (google_sub, to_email, company, subject, source_url,
                 message_id, thread_id, rfc_message_id, in_reply_to,
                 parent_send_id, is_followup, success, error, track_id,
                 tracked_link, link_name, sent_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        if using_postgres():
            with conn.cursor() as cur:
                cur.executemany(query, rows)
        else:
            conn.executemany(query, rows)


def get_send(google_sub, send_id):
    """Fetch one send row owned by this user."""
    with _db() as conn:
        return _one(
            conn,
            "SELECT * FROM sends WHERE google_sub = ? AND id = ?",
            (google_sub, send_id),
        )


def latest_send_to(google_sub, to_email):
    """Most recent successful send to this email address."""
    if not to_email:
        return None
    with _db() as conn:
        return _one(
            conn,
            """
            SELECT * FROM sends
            WHERE google_sub = ? AND LOWER(to_email) = ? AND success = 1
            ORDER BY id DESC
            LIMIT 1
            """,
            (google_sub, to_email.strip().lower()),
        )


def get_thread_context(google_sub, send_id=None, to_email=None):
    """Resolve Gmail threadId and RFC 5322 In-Reply-To/References for a follow-up."""
    target = None
    if send_id is not None:
        row = get_send(google_sub, send_id)
        if row and row.get("success"):
            target = row
    elif to_email:
        target = latest_send_to(google_sub, to_email)

    if not target:
        return None

    root_id = target.get("parent_send_id") or target["id"]
    tid = target.get("thread_id")

    with _db() as conn:
        if tid:
            msgs = _rows(
                conn,
                """
                SELECT * FROM sends
                WHERE google_sub = ? AND success = 1
                  AND (thread_id = ? OR id = ? OR parent_send_id = ?)
                ORDER BY id ASC
                """,
                (google_sub, tid, root_id, root_id),
            )
        else:
            msgs = _rows(
                conn,
                """
                SELECT * FROM sends
                WHERE google_sub = ? AND success = 1
                  AND (id = ? OR parent_send_id = ?)
                ORDER BY id ASC
                """,
                (google_sub, root_id, root_id),
            )

    if not msgs:
        msgs = [target]

    rfc_ids = [m["rfc_message_id"] for m in msgs if m.get("rfc_message_id")]
    resolved_tid = next((m["thread_id"] for m in reversed(msgs) if m.get("thread_id")), None)
    root_msg = msgs[0]
    latest_msg = msgs[-1]

    return {
        "root_send_id": root_msg["id"],
        "latest_send_id": latest_msg["id"],
        "thread_id": resolved_tid,
        "in_reply_to": rfc_ids[-1] if rfc_ids else None,
        "references": " ".join(rfc_ids) if rfc_ids else None,
        "original_subject": root_msg.get("subject"),
        "latest_subject": latest_msg.get("subject"),
        "to_email": target["to_email"],
        "company": target.get("company") or root_msg.get("company"),
        "source_url": target.get("source_url") or root_msg.get("source_url"),
        "link_name": target.get("link_name") or root_msg.get("link_name"),
        "followup_count": max(0, len(msgs) - 1),
    }


def followup_threads(google_sub, max_rows=1000):
    """Aggregate successful sends into conversation threads for follow-up evaluation."""
    with _db() as conn:
        rows = _rows(
            conn,
            """
            SELECT id, to_email, company, subject, source_url, message_id,
                   thread_id, rfc_message_id, in_reply_to, parent_send_id,
                   is_followup, track_id, tracked_link, link_name,
                   open_count, first_opened_at, last_opened_at, sent_at
            FROM sends
            WHERE google_sub = ? AND success = 1
            ORDER BY id DESC
            LIMIT ?
            """,
            (google_sub, max_rows),
        )

    rows.reverse()
    groups = {}
    for r in rows:
        key = r.get("thread_id") or f"root:{r.get('parent_send_id') or r['id']}"
        groups.setdefault(key, []).append(r)

    threads = []
    for msgs in groups.values():
        root = msgs[0]
        latest = msgs[-1]
        opens = sum((m.get("open_count") or 0) for m in msgs)
        first_opens = [m["first_opened_at"] for m in msgs if m.get("first_opened_at")]
        last_opens = [m["last_opened_at"] for m in msgs if m.get("last_opened_at")]
        tid = next((m["thread_id"] for m in reversed(msgs) if m.get("thread_id")), None)
        rfc_id = next((m["rfc_message_id"] for m in reversed(msgs) if m.get("rfc_message_id")), None)

        threads.append(
            {
                "send_id": root["id"],
                "latest_send_id": latest["id"],
                "to_email": root["to_email"],
                "company": root.get("company") or latest.get("company"),
                "subject": root.get("subject"),
                "latest_subject": latest.get("subject"),
                "source_url": root.get("source_url"),
                "thread_id": tid,
                "rfc_message_id": rfc_id,
                "sent_at": root.get("sent_at"),
                "last_sent_at": latest.get("sent_at"),
                "followup_count": max(0, len(msgs) - 1),
                "open_count": opens,
                "first_opened_at": min(first_opens) if first_opens else None,
                "last_opened_at": max(last_opens) if last_opens else None,
                "has_tracked_link": any(bool(m.get("track_id")) for m in msgs),
                "link_name": root.get("link_name") or latest.get("link_name"),
            }
        )

    threads.sort(key=lambda t: (t.get("last_sent_at") or "", t["latest_send_id"]), reverse=True)
    return threads

def recent_sends(google_sub, limit=20, offset=0, sort="recent"):
    order_clause = (
        "ORDER BY CASE WHEN last_opened_at IS NULL THEN 1 ELSE 0 END, last_opened_at DESC, id DESC"
        if sort == "opened"
        else "ORDER BY id DESC"
    )
    with _db() as conn:
        return _rows(
            conn,
            f"SELECT * FROM sends WHERE google_sub = ? {order_clause} LIMIT ? OFFSET ?",
            (google_sub, limit, offset),
        )

def total_sends_count(google_sub):
    with _db() as conn:
        row = _one(
            conn,
            "SELECT COUNT(*) AS n FROM sends WHERE google_sub = ?",
            (google_sub,),
        )
    return row["n"] if row else 0

def link_activity(google_sub, limit=100):
    """Every tracked send with its open data, including the never-opened ones.

    company_open_stats only returns rows that were opened, which hides the most
    actionable case of all: sent days ago, never opened.
    """
    with _db() as conn:
        return _rows(
            conn,
            """
            SELECT id, to_email, company, subject, sent_at,
                   open_count, first_opened_at, last_opened_at
            FROM sends
            WHERE google_sub = ?
              AND success = 1
              AND track_id IS NOT NULL
            ORDER BY id DESC
            LIMIT ?
            """,
            (google_sub, limit),
        )


def company_open_stats(google_sub, limit=20, offset=0, sort="latest"):
    """Company-level open counts across the user's successful sends.
    Defaults to sorting by latest view (last_opened_at DESC) so recent opens
    appear at the top rather than high-open emails from months ago.
    """
    if sort == "opens":
        order_clause = "ORDER BY total_opens DESC, CASE WHEN MAX(last_opened_at) IS NULL THEN 1 ELSE 0 END, MAX(last_opened_at) DESC, company ASC"
    else:
        order_clause = "ORDER BY CASE WHEN MAX(last_opened_at) IS NULL THEN 1 ELSE 0 END, MAX(last_opened_at) DESC, total_opens DESC, company ASC"

    with _db() as conn:
        rows = _rows(
            conn,
            f"""
            SELECT
                company,
                SUM(open_count) AS total_opens,
                SUM(CASE WHEN open_count > 0 THEN 1 ELSE 0 END) AS opened_sends,
                MIN(first_opened_at) AS first_opened_at,
                MAX(last_opened_at) AS last_opened_at
            FROM sends
            WHERE google_sub = ?
              AND success = 1
              AND company IS NOT NULL
              AND TRIM(company) != ''
              AND open_count > 0
            GROUP BY company
            {order_clause}
            LIMIT ? OFFSET ?
            """,
            (google_sub, limit, offset),
        )
    return rows

def total_company_opens_count(google_sub):
    with _db() as conn:
        row = _one(
            conn,
            """
            SELECT COUNT(DISTINCT company) AS n
            FROM sends
            WHERE google_sub = ?
              AND success = 1
              AND company IS NOT NULL
              AND TRIM(company) != ''
              AND open_count > 0
            """,
            (google_sub,),
        )
    return row["n"] if row else 0

def sent_today(google_sub):
    """Successful sends today (since UTC midnight) — the daily cap is enforced on this."""
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    with _db() as conn:
        row = _one(
            conn,
            "SELECT COUNT(*) AS n FROM sends WHERE google_sub = ? AND success = 1 AND sent_at >= ?",
            (google_sub, today_start),
        )
    return row["n"] if row else 0

def last_send_id(google_sub):
    """Highest send id for this user (0 if none) - the baseline for a new outreach goal."""
    with _db() as conn:
        row = _one(conn, "SELECT MAX(id) AS m FROM sends WHERE google_sub = ?", (google_sub,))
    return int(row["m"] or 0) if row else 0


def sent_after(google_sub, after_id):
    """(sends, distinct companies) for successful first-touch sends with id > after_id."""
    with _db() as conn:
        row = _one(
            conn,
            """
            SELECT COUNT(*) AS n, COUNT(DISTINCT LOWER(COALESCE(company, to_email))) AS c
            FROM sends
            WHERE google_sub = ? AND success = 1 AND is_followup = 0 AND id > ?
            """,
            (google_sub, int(after_id)),
        )
    return (row["n"], row["c"]) if row else (0, 0)


def already_contacted(google_sub, emails):
    """Returns the subset of `emails` the user has already successfully mailed."""
    if not emails:
        return set()
    lowered = [e.lower() for e in emails]
    placeholders = ",".join(["?"] * len(lowered))
    with _db() as conn:
        rows = _rows(
            conn,
            f"""
            SELECT DISTINCT LOWER(to_email) AS e FROM sends
            WHERE google_sub = ? AND success = 1
              AND LOWER(to_email) IN ({placeholders})
            """,
            (google_sub, *lowered),
        )
    return {r["e"] for r in rows}


def contacted_domains(google_sub, days):
    """Company domains this user successfully mailed in the last `days` days."""
    since = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat(timespec="seconds")
    with _db() as conn:
        rows = _rows(
            conn,
            "SELECT DISTINCT LOWER(to_email) AS e FROM sends WHERE google_sub = ? AND success = 1 AND sent_at >= ?",
            (google_sub, since),
        )
    return {r["e"].rsplit("@", 1)[1] for r in rows if r.get("e") and "@" in r["e"]}


# --- Files ---
#
# NOTE: file bytes are stored in the database. That is a deliberate stopgap, not
# the end state. It is fine at this size -- a resume is a few hundred KB and the
# per-user ceilings in config keep it bounded -- and it avoids paying for and
# operating a second service before there are users to justify one.
#
# ON SCALE, MOVE TO OBJECT STORAGE (Cloudflare R2, S3, Supabase Storage).
# Database rows are a bad home for blobs: they bloat backups, slow restores, and
# Postgres bills for space that object storage gives away almost free.
#
# The migration is deliberately cheap: only save_file and read_file touch the
# bytes. Swap those two to put/get against a bucket -- keeping the same file id
# as the object key -- and every caller, route, and email link keeps working
# untouched. Existing rows can be backfilled by streaming them into the bucket
# and then dropping the data column.

def save_file(file_id, google_sub, filename, content_type, data):
    with _db() as conn:
        conn.execute(
            _sql(
                """
                INSERT INTO files (id, google_sub, filename, content_type, size, data, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """
            ),
            (file_id, google_sub, filename, content_type, len(data), data, _now()),
        )


def read_file(file_id):
    """(data, filename, content_type) for serving, or None.

    No owner check: the id is the capability, exactly like an unlisted link —
    which is the point, since the recipient opening it is not signed in.
    """
    with _db() as conn:
        row = _one(
            conn,
            "SELECT data, filename, content_type FROM files WHERE id = ?",
            (file_id,),
        )
    if not row:
        return None
    # sqlite returns bytes; psycopg can return a memoryview.
    return bytes(row["data"]), row["filename"], row["content_type"]


def list_files(google_sub):
    """This user's files, newest first. Never selects the bytes."""
    with _db() as conn:
        return _rows(
            conn,
            """
            SELECT id, filename, content_type, size, created_at
            FROM files WHERE google_sub = ? ORDER BY created_at DESC
            """,
            (google_sub,),
        )


def delete_file(google_sub, file_id):
    """Delete one of this user's files, scoped by owner so an id alone cannot
    delete someone else's. True if a row went away."""
    with _db() as conn:
        existing = _one(
            conn, "SELECT id FROM files WHERE id = ? AND google_sub = ?", (file_id, google_sub)
        )
        if not existing:
            return False
        conn.execute(
            _sql("DELETE FROM files WHERE id = ? AND google_sub = ?"), (file_id, google_sub)
        )
    return True


def delete_user_data(google_sub):
    """Permanently remove everything stored for one Google account.

    Returns per-table row counts. One transaction: either all of it goes or
    none of it does. Visitor rows are keyed by IP, not by account, so they are
    not part of this (the privacy policy says so).
    """
    counts = {}
    with _db() as conn:
        for table in ("sends", "files", "links"):
            counts[table] = (
                _one(
                    conn,
                    f"SELECT COUNT(*) AS n FROM {table} WHERE google_sub = ?",
                    (google_sub,),
                )
                or {"n": 0}
            )["n"]
            conn.execute(_sql(f"DELETE FROM {table} WHERE google_sub = ?"), (google_sub,))
        # Per-user goal state lives in oauth_kv under the account id.
        for collection in ("outreach_goal", "autopilot", "autopilot_day", "autopilot_lock"):
            conn.execute(
                _sql("DELETE FROM oauth_kv WHERE collection = ? AND kv_key = ?"),
                (collection, google_sub),
            )
        cur = conn.execute(_sql("DELETE FROM users WHERE google_sub = ?"), (google_sub,))
        counts["account"] = 1 if cur.rowcount else 0
    return counts


def kv_keys():
    """Every (collection, key) in oauth_kv - used to find a user's OAuth rows."""
    with _db() as conn:
        rows = _rows(conn, "SELECT collection, kv_key FROM oauth_kv")
    return [(r["collection"], r["kv_key"]) for r in rows]


def user_storage_used(google_sub):
    with _db() as conn:
        row = _one(
            conn,
            "SELECT COALESCE(SUM(size), 0) AS n FROM files WHERE google_sub = ?",
            (google_sub,),
        )
    return row["n"] if row else 0


def touch_visitor(ip, path, user_agent, played_video=False):
    """Log a site visit. Returns True if this is a new visitor today."""
    today = _now()[:10]  # YYYY-MM-DD
    with _db() as conn:
        row = _one(conn, "SELECT last_seen FROM visitors WHERE ip = ?", (ip,))
        is_new = not row or row["last_seen"][:10] != today
        
        updates = [
            "visit_count = visitors.visit_count + 1",
            "last_seen = EXCLUDED.last_seen",
            "path = EXCLUDED.path"
        ]
        if played_video:
            updates.append("played_video = 1")
            
        update_clause = ",\n                    ".join(updates)
        
        insert_cols = "ip, path, user_agent, first_seen, last_seen"
        insert_vals = "?, ?, ?, ?, ?"
        if played_video:
            insert_cols += ", played_video"
            insert_vals += ", 1"
            
        conn.execute(
            _sql(
                f"""
                INSERT INTO visitors ({insert_cols})
                VALUES ({insert_vals})
                ON CONFLICT (ip) DO UPDATE SET
                    {update_clause}
                """
            ),
            (ip, path, user_agent, _now(), _now()),
        )
    return is_new

def set_visitor_geo(ip, country=None, region=None, city=None, org=None):
    with _db() as conn:
        conn.execute(
            _sql(
                """
                UPDATE visitors
                   SET country = ?, region = ?, city = ?, org = ?
                 WHERE ip = ?
                """
            ),
            (country, region, city, org, ip),
        )

def admin_totals():
    """Site-wide aggregates for the admin dashboard overview."""
    with _db() as conn:
        s = _one(
            conn,
            """
            SELECT
                SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS sent,
                SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failed
            FROM sends
            """,
        )
        u = _one(conn, "SELECT COUNT(*) AS n FROM users")
        v = _one(conn, "SELECT COUNT(*) AS n FROM visitors")
    return {
        "users": u["n"] if u else 0,
        "sent": s["sent"] if s else 0,
        "failed": s["failed"] if s else 0,
        "visitors": v["n"] if v else 0,
    }

def admin_list_users():
    """Every user with their send counts, most active first. Admin panel only."""
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    with _db() as conn:
        return _rows(
            conn,
            """
            SELECT u.google_sub, u.email, u.name, u.role, u.link,
                   u.linkedin_url, u.github_url, u.reason_for_job_change, u.extra_data,
                   u.plan, u.subscribed_at, u.subscription_ends_at, u.created_at,
                   COALESCE(SUM(CASE WHEN s.success = 1 THEN 1 ELSE 0 END), 0) AS sent,
                   COALESCE(SUM(CASE WHEN s.success = 0 THEN 1 ELSE 0 END), 0) AS failed,
                   COALESCE(SUM(CASE WHEN s.success = 1 AND s.sent_at >= ? THEN 1 ELSE 0 END), 0) AS sent_today,
                   MAX(s.sent_at) AS last_sent_at
            FROM users u
            LEFT JOIN sends s ON s.google_sub = u.google_sub
            GROUP BY u.google_sub, u.email, u.name, u.role, u.link,
                     u.linkedin_url, u.github_url, u.reason_for_job_change, u.extra_data,
                     u.plan, u.subscribed_at, u.subscription_ends_at, u.created_at
            ORDER BY sent DESC, u.created_at DESC
            """,
            (today_start,),
        )

def admin_list_visitors(page=1, per_page=100):
    """Paginated visitor log, most recently active first."""
    offset = (max(1, page) - 1) * per_page
    with _db() as conn:
        total = _one(conn, "SELECT COUNT(*) AS n FROM visitors")
        unique = _one(conn, "SELECT COUNT(DISTINCT ip) AS n FROM visitors")
        hits = _one(conn, "SELECT COALESCE(SUM(visit_count), 0) AS n FROM visitors")
        rows = _rows(
            conn,
            "SELECT * FROM visitors ORDER BY last_seen DESC LIMIT ? OFFSET ?",
            (per_page, offset),
        )
    return {
        "visitors": rows,
        "total": total["n"] if total else 0,
        "unique_ips": unique["n"] if unique else 0,
        "total_hits": hits["n"] if hits else 0,
        "page": page,
        "pages": ((total["n"] if total else 0) + per_page - 1) // per_page,
    }


def kv_get(collection: str, key: str):
    """Fetch one JSON dict from oauth_kv if present and unexpired, else None."""
    now = time.time()
    with _db() as conn:
        row = _one(
            conn,
            "SELECT value_json, expires_at FROM oauth_kv WHERE collection = ? AND kv_key = ?",
            (collection, key),
        )
        if not row:
            return None, None
        exp = row.get("expires_at")
        if exp is not None and exp <= now:
            conn.execute(
                _sql("DELETE FROM oauth_kv WHERE collection = ? AND kv_key = ?"),
                (collection, key),
            )
            return None, None
    try:
        value = json.loads(row["value_json"])
    except Exception:
        return None, None
    remaining = max(0.0, exp - now) if exp is not None else None
    return value, remaining


def kv_put(collection: str, key: str, value: dict, ttl_seconds: float | None = None):
    """Upsert a JSON dict into oauth_kv with an optional TTL in seconds."""
    now = time.time()
    exp = (now + float(ttl_seconds)) if ttl_seconds is not None else None
    payload = json.dumps(dict(value))
    with _db() as conn:
        conn.execute(
            _sql(
                """
                INSERT INTO oauth_kv (collection, kv_key, value_json, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(collection, kv_key) DO UPDATE SET
                    value_json = excluded.value_json,
                    expires_at = excluded.expires_at
                """
            ),
            (collection, key, payload, exp),
        )
        # Opportunistically purge expired rows (cheap indexed delete).
        conn.execute(
            _sql("DELETE FROM oauth_kv WHERE expires_at IS NOT NULL AND expires_at <= ?"),
            (now,),
        )


def kv_delete(collection: str, key: str) -> bool:
    """Delete one entry from oauth_kv, returning True if a row was removed."""
    with _db() as conn:
        cur = conn.execute(
            _sql("DELETE FROM oauth_kv WHERE collection = ? AND kv_key = ?"),
            (collection, key),
        )
        return bool(cur.rowcount)
