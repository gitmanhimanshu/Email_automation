"""Autopilot: a cron job that finds fresh jobs, finds a published hiring address,
and sends the user's own application - for users who switched it on.

How it is meant to be run (on the server, from cron):

    docker compose exec -T setu python -m remote.autopilot
    docker compose exec -T setu python -m remote.autopilot --dry-run      # nothing is sent
    docker compose exec -T setu python -m remote.autopilot --user SUB     # one account

Guard rails, all enforced here and not left to a model:

  * Off unless AUTOPILOT_ENABLED=true on the server AND the user opted in.
  * Each user is processed in their own task; one failing never stops another.
  * Per UTC day the goal is clamped to 5..10 sends (never above the plan's own
    daily limit). A run keeps looping through companies until that goal is met,
    the candidates run out, or the time budget ends. Later runs the same day top
    up the shortfall instead of repeating the whole goal.
  * A recipient is only used when it is a hiring address on the company's own
    domain, cited to the page it was found on, and the domain accepts mail.
  * Never the same address twice, never the same company within the cooldown,
    never anything the user blocked.
  * Emails come from the template and pitch the user wrote and approved when
    they turned autopilot on. There is no model on the server writing mail.

The Gmail access comes from the sign-in grant the user already gave: the
OAuth layer keeps the Google refresh token encrypted, and each run exchanges it
for a short-lived access token that is used and discarded.
"""
import argparse
import asyncio
import base64
import json
import random
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import config, crawler, jobs, oauth_store, rules, storage, verify

SETTINGS_KV = "autopilot"
DAY_KV = "autopilot_day"
LOCK_KV = "autopilot_lock"
TOKEN_COLLECTION = "mcp-upstream-tokens"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"

ALLOWED_PLACEHOLDERS = ("company", "job_title", "job_source", "name", "pitch")
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")

DEFAULT_SUBJECT = "Application for {job_title} at {company}"
DEFAULT_BODY = (
    "Hi {company} team,\n\n"
    "I saw the {job_title} opening ({job_source}) and would like to apply.\n\n"
    "{pitch}\n\n"
    "My resume is linked below. I'd be glad to talk if it looks like a fit.\n\n"
    "Thank you for your time,\n"
    "{name}"
)
OPT_OUT_LINE = 'If this is not relevant, just reply "no" and I will not write again.'

MAX_LAST_RUNS = 5


# --- Settings ---------------------------------------------------------------

def get_settings(sub):
    value, _ = storage.kv_get(SETTINGS_KV, sub)
    return dict(value or {})


def save_settings(sub, settings):
    settings["updated_at"] = _utc_now().isoformat(timespec="seconds")
    storage.kv_put(SETTINGS_KV, sub, settings)


def daily_goal(settings):
    """The per-day target, clamped to the allowed band (default: the minimum)."""
    try:
        wanted = int((settings or {}).get("daily_target") or config.AUTOPILOT_MIN_TARGET)
    except (TypeError, ValueError):
        wanted = config.AUTOPILOT_MIN_TARGET
    return max(config.AUTOPILOT_MIN_TARGET, min(config.AUTOPILOT_MAX_TARGET, wanted))


def template_problem(text, label):
    """Why a template is unusable, or None."""
    unknown = sorted({m for m in _PLACEHOLDER_RE.findall(text or "") if m not in ALLOWED_PLACEHOLDERS})
    if unknown:
        return (
            f"{label} uses unknown placeholder(s) {', '.join('{' + u + '}' for u in unknown)}. "
            f"Allowed: {', '.join('{' + p + '}' for p in ALLOWED_PLACEHOLDERS)}."
        )
    return None


def render_template(template, values):
    """Fill {placeholders}; anything not allowed is left untouched, never evaluated."""
    def swap(match):
        key = match.group(1)
        return str(values[key]) if key in ALLOWED_PLACEHOLDERS and key in values else match.group(0)

    return _PLACEHOLDER_RE.sub(swap, template or "")


def render_email(settings, *, company, job_title, job_source, name):
    values = {
        "company": company or "your",
        "job_title": job_title or "open",
        "job_source": job_source or "a public job board",
        "name": name or "",
        "pitch": (settings.get("pitch") or "").strip(),
    }
    subject = render_template(settings.get("subject_template") or DEFAULT_SUBJECT, values)
    body = render_template(settings.get("body_template") or DEFAULT_BODY, values).rstrip()
    if OPT_OUT_LINE not in body:
        body += f"\n\n{OPT_OUT_LINE}"
    return " ".join(subject.split())[:200], body


def is_blocked(settings, email):
    blocked = {b.lower() for b in (settings.get("blocked") or [])}
    address = (email or "").lower()
    domain = address.rsplit("@", 1)[-1]
    return address in blocked or domain in blocked


# --- Per-day counter and per-user lock --------------------------------------

def _utc_now():
    return datetime.now(timezone.utc)


def _today():
    return _utc_now().strftime("%Y-%m-%d")


def sent_by_autopilot_today(sub):
    value, _ = storage.kv_get(DAY_KV, sub)
    if value and value.get("date") == _today():
        return int(value.get("sent", 0))
    return 0


def _bump_day_counter(sub, n=1):
    storage.kv_put(DAY_KV, sub, {"date": _today(), "sent": sent_by_autopilot_today(sub) + n}, 3 * 86400)


def _acquire_lock(sub):
    value, _ = storage.kv_get(LOCK_KV, sub)
    if value:
        return False
    storage.kv_put(LOCK_KV, sub, {"since": time.time()}, config.AUTOPILOT_RUN_BUDGET_S + 180)
    return True


def _release_lock(sub):
    storage.kv_delete(LOCK_KV, sub)


# --- Gmail access from the stored sign-in grant ------------------------------

def _record_sub(record):
    """The Google account id a stored upstream token set belongs to, or None."""
    claims = record.get("upstream_claims") or {}
    if claims.get("sub"):
        return str(claims["sub"])
    id_token = (record.get("raw_token_data") or {}).get("id_token")
    if isinstance(id_token, str) and id_token.count(".") == 2:
        try:
            payload = id_token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            sub = json.loads(base64.urlsafe_b64decode(payload)).get("sub")
            return str(sub) if sub else None
        except Exception:
            return None
    return None


async def collect_refresh_tokens(subs):
    """{sub: [refresh_token, ...]} newest first, for the accounts in `subs`."""
    wanted = set(subs)
    found = {sub: [] for sub in wanted}
    if not wanted:
        return found
    store = oauth_store.build_oauth_storage()
    for collection, key in await asyncio.to_thread(storage.kv_keys):
        if collection != TOKEN_COLLECTION:
            continue
        try:
            record = await store.get(key, collection=collection)
        except Exception:
            continue
        if not record or not record.get("refresh_token"):
            continue
        if "gmail.send" not in (record.get("scope") or ""):
            continue
        sub = _record_sub(record)
        if sub in wanted:
            found[sub].append((float(record.get("created_at") or 0), record["refresh_token"]))
    return {sub: [t for _, t in sorted(items, reverse=True)] for sub, items in found.items()}


async def mint_access_token(refresh_token):
    """(access_token, error). A refused grant is reported, never retried blindly."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                TOKEN_ENDPOINT,
                data={
                    "client_id": config.GOOGLE_CLIENT_ID,
                    "client_secret": config.GOOGLE_CLIENT_SECRET,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
    except Exception as exc:
        return None, f"network: {exc}"
    if response.status_code == 200 and response.json().get("access_token"):
        return response.json()["access_token"], None
    try:
        error = response.json().get("error", f"http_{response.status_code}")
    except Exception:
        error = f"http_{response.status_code}"
    return None, error


async def _access_token_for(refresh_tokens):
    last_error = "no_refresh_token"
    for refresh_token in refresh_tokens or []:
        token, error = await mint_access_token(refresh_token)
        if token:
            return token, None
        last_error = error
        if error and error.startswith("network"):
            break
    return None, last_error


# --- Finding candidates ------------------------------------------------------

def _job_age_days(posted_at):
    """Days since the posting, or None when the date cannot be read."""
    if posted_at in (None, ""):
        return None
    try:
        if isinstance(posted_at, (int, float)):
            stamp = float(posted_at)
            stamp = stamp / 1000 if stamp > 1e11 else stamp
            when = datetime.fromtimestamp(stamp, timezone.utc)
        else:
            when = datetime.fromisoformat(str(posted_at).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None
    return max(0.0, (_utc_now() - when).total_seconds() / 86400)


# Hosts that show up inside job descriptions but are not the hiring company.
_NOT_A_COMPANY = {
    "youtube.com", "youtu.be", "linkedin.com", "lnkd.in", "github.com", "gitlab.com", "twitter.com",
    "x.com", "facebook.com", "instagram.com", "medium.com", "substack.com", "notion.so", "google.com",
    "forms.gle", "bit.ly", "t.co", "goo.gl", "calendly.com", "typeform.com", "airtable.com",
    "lever.co", "greenhouse.io", "ashbyhq.com", "workable.com", "smartrecruiters.com", "recruitee.com",
    "breezy.hr", "bamboohr.com", "wellfound.com", "angel.co", "remotive.com", "remotive.io", "remoteok.com",
    "weworkremotely.com", "himalayas.app", "arbeitnow.com", "jobicy.com", "workingnomads.com",
    "ycombinator.com", "wikipedia.org", "indeed.com", "glassdoor.com", "naukri.com",
}
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu", "or", "ne"}


def registered_domain(host):
    """acme.co.uk / careers.acme.com -> acme.co.uk / acme.com (a light public-suffix guess)."""
    labels = [l for l in (host or "").lower().strip(".").split(".") if l]
    if len(labels) <= 2:
        return ".".join(labels)
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _slug(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def domain_matches_company(domain, company):
    """Does this domain plausibly belong to the company named in the posting?"""
    root = _slug(registered_domain(domain).split(".")[0])
    name = _slug(company)
    if len(root) < 3 or not name:
        return False
    return root in name or name in root


def _queries(settings):
    raw = settings.get("query") or ""
    parts = [p.strip() for p in re.split(r"[,|]", raw) if p.strip()]
    return parts[:5] or [""]


async def discover_candidates(settings):
    """Fresh postings as {company, domain, job_title, job_source, emails, source_url}.

    Every query (the user may list several, comma separated) is searched twice: first
    for postings that already carry a published address, then in general. Those with an
    address come first; the rest follow in the order the job search ranked them
    (relevance, then newest).
    """
    seen, with_email, without = set(), [], []
    last_error, any_ok = None, False
    for query in _queries(settings):
        for only_email in (True, False):
            result = await jobs.search_jobs(
                query=query,
                location=settings.get("location") or None,
                remote_only=bool(settings.get("remote_only")),
                has_email_only=only_email,
                limit=50,
            )
            if not result.get("success"):
                last_error = result.get("error") or "job search failed"
                continue
            any_ok = True
            for job in result.get("jobs") or []:
                age = _job_age_days(job.get("posted_at"))
                if age is not None and age > config.AUTOPILOT_JOB_MAX_AGE_DAYS:
                    continue
                emails = [e for e in (job.get("emails") or []) if e]
                company = (job.get("company") or "").strip()
                domain = registered_domain(job.get("company_domain") or "") or None
                if emails:
                    # an address in the posting itself is authoritative for the company
                    domain = registered_domain(emails[0].rsplit("@", 1)[1])
                    if domain in verify.CONSUMER_DOMAINS:
                        domain = None  # a personal mailbox: usable only if verify allows it, never crawled
                elif not domain or domain in _NOT_A_COMPANY or not domain_matches_company(domain, company):
                    continue
                if domain in _NOT_A_COMPANY:
                    continue
                key = domain or emails[0].lower()
                if key in seen:
                    continue
                seen.add(key)
                candidate = {
                    "company": company or domain,
                    "domain": domain,
                    "job_title": (job.get("title") or "").strip(),
                    "job_source": job.get("source_label") or job.get("source") or "a public job board",
                    "emails": emails,
                    "summary": job.get("summary") or "",
                    "source_url": job.get("source_url") or job.get("apply_url"),
                }
                (with_email if emails else without).append(candidate)
    if not any_ok:
        return [], last_error or "job search failed"
    return (with_email + without)[: config.AUTOPILOT_MAX_COMPANIES], None


def pick_contact(entries, domain):
    """The best published hiring address from crawler entries, or None."""
    for entry in entries or []:
        if entry.get("category") != "hiring":
            continue
        if not entry.get("mx_ok") or not entry.get("source_url"):
            continue
        if entry.get("archived") or "web.archive.org" in entry["source_url"]:
            continue  # an old snapshot may be years stale; fine for a human to judge, not for autopilot
        if domain and not entry.get("same_domain"):
            continue
        return {"email": entry["email"].lower(), "source_url": entry["source_url"]}
    return None


_APPLY_CUES = re.compile(
    r"(send|email|e-mail|mail|forward|submit)[^.\n]{0,60}(cv|resume|r\u00e9sum\u00e9|application|portfolio|profile)"
    r"|apply[^.\n]{0,25}(e-?mail|mail|send|write|at|via|to|by)\b|applications? (to|at|via)",
    re.IGNORECASE,
)


def posting_email_ok(address, summary):
    """May an address found inside a job description be used to apply?

    A hiring-style address (careers@, jobs@, hr@, talent@ ...) is. Anything else - a
    values@ or belonging@ inbox mentioned for accommodations, say - only counts when the
    text right before it tells candidates to send their application there.
    """
    if crawler._classify_email(address.lower())[0] == "hiring":
        return True
    text = summary or ""
    at = text.lower().find(address.lower())
    if at < 0:
        return False
    return bool(_APPLY_CUES.search(text[max(0, at - 160): at + 40]))


async def find_contact(candidate):
    """(contact, how, reason): normal deep crawl first, exhaustive only if that finds nothing."""
    domain = candidate.get("domain")
    for address in candidate.get("emails") or []:
        if not posting_email_ok(address, candidate.get("summary")):
            continue
        host = address.rsplit("@", 1)[1].lower()
        if domain and not (host == domain or host.endswith("." + domain) or domain.endswith("." + host)):
            continue
        check = await asyncio.to_thread(
            verify.check, address, candidate.get("source_url"), candidate.get("company")
        )
        if check.get("ok"):
            return {"email": address.lower(), "source_url": candidate["source_url"]}, "job_posting", None

    if not domain:
        return None, None, "no_domain"

    for exhaustive in (False, True):
        try:
            found = await crawler.find_company_contacts(
                domain, max_pages=8, deep=True, exhaustive=exhaustive
            )
        except Exception as exc:
            return None, None, f"crawl_error: {exc}"
        if not found.get("success", True) and found.get("error"):
            return None, None, "crawl_failed"
        contact = pick_contact(found.get("emails"), domain)
        if contact:
            check = await asyncio.to_thread(
                verify.check, contact["email"], contact["source_url"], candidate.get("company")
            )
            if check.get("ok"):
                return contact, "exhaustive_crawl" if exhaustive else "crawl", None
    return None, None, "no_published_hiring_email"


# --- One user ----------------------------------------------------------------

def _is_auth_failure(result):
    text = str((result or {}).get("error") or "").lower()
    return any(
        marker in text
        for marker in ("invalid_grant", "invalid credentials", "unauthorized", "401", "insufficient authentication")
    )


def _log_run(sub, settings, summary):
    runs = list(settings.get("last_runs") or [])
    runs.insert(0, summary)
    settings["last_runs"] = runs[:MAX_LAST_RUNS]
    settings["last_state"] = summary.get("state")
    save_settings(sub, settings)


async def run_user(sub, refresh_tokens=None, *, dry_run=False):
    """Run autopilot for one account. Always returns a summary dict; never raises."""
    started = _utc_now()
    summary = {
        "sub": sub, "state": "skipped", "reason": None, "sent": 0, "goal": None,
        "tried": 0, "skipped": {}, "dry_run": bool(dry_run),
        "started_at": started.isoformat(timespec="seconds"),
    }
    locked = False
    try:
        settings = get_settings(sub)
        if not settings.get("enabled") or not settings.get("consent_at"):
            summary["reason"] = "autopilot is off for this account"
            return summary
        if not config.AUTOPILOT_ENABLED and not dry_run:
            summary["reason"] = "autopilot is off on this server"
            return summary

        user = storage.get_user(sub)
        if not user:
            summary["reason"] = "account no longer exists"
            return summary

        problem = rules.link_problem(user)
        if problem:
            summary.update(state="blocked", reason=problem)
            return summary
        problem = rules.plan_problem(user, sub)
        if problem:
            summary.update(state="blocked_daily_limit", reason=problem)
            return summary

        goal = daily_goal(settings)
        quota_left = max(0, rules.daily_limit_for(user) - storage.sent_today(sub))
        already = sent_by_autopilot_today(sub)
        need = min(goal - already, quota_left)
        summary["goal"] = goal
        if need <= 0:
            summary.update(state="already_met", reason=f"{already}/{goal} already sent today")
            return summary

        if not _acquire_lock(sub):
            summary["reason"] = "a run for this account is already in progress"
            return summary
        locked = True

        access_token = None
        if not dry_run:
            access_token, error = await _access_token_for(refresh_tokens)
            if not access_token:
                settings["needs_reauth"] = True
                summary.update(state="needs_reauth", reason=f"Google refused the saved sign-in ({error}); the user must sign in again")
                _log_run(sub, settings, summary)
                return summary
            settings.pop("needs_reauth", None)

        candidates, error = await discover_candidates(settings)
        if error:
            summary.update(state="error", reason=error)
            _log_run(sub, settings, summary)
            return summary

        await _work_through(sub, settings, user, access_token, candidates, need, summary, dry_run)
        total_today = already + summary["sent"]
        if dry_run:
            summary["state"] = "dry_run"
        else:
            if total_today >= goal:
                summary["state"] = "complete"
            elif summary["state"] == "working":
                summary["state"] = "exhausted"
            summary["finished_at"] = _utc_now().isoformat(timespec="seconds")
            _log_run(sub, settings, summary)
        return summary
    except Exception as exc:  # one account must never take the others down
        summary.update(state="error", reason=f"{type(exc).__name__}: {exc}")
        return summary
    finally:
        if locked:
            _release_lock(sub)


async def _work_through(sub, settings, user, access_token, candidates, need, summary, dry_run):
    from . import tools  # late: tools imports the FastMCP app

    identity = {"sub": sub, "email": user.get("email"), "name": user.get("name")}
    contacted_domains = storage.contacted_domains(sub, config.AUTOPILOT_DOMAIN_COOLDOWN_DAYS)
    deadline = time.monotonic() + config.AUTOPILOT_RUN_BUDGET_S
    skipped = summary["skipped"]
    sent_log = []
    pdf_cache = {}
    summary["state"] = "working"

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    wave = max(1, config.AUTOPILOT_CRAWL_WAVE)
    for start in range(0, len(candidates), wave):
        if summary["sent"] >= need:
            break
        if time.monotonic() >= deadline:
            summary["state"] = "time_budget"
            break
        batch = candidates[start:start + wave]
        found = await asyncio.gather(*(find_contact(c) for c in batch), return_exceptions=True)

        for candidate, outcome in zip(batch, found):
            if summary["sent"] >= need:
                break
            if time.monotonic() >= deadline:
                summary["state"] = "time_budget"
                break
            summary["tried"] += 1
            if isinstance(outcome, Exception):
                skip("crawl_error")
                continue
            contact, how, reason = outcome
            if not contact:
                skip(reason or "no_contact")
                continue

            email = contact["email"]
            domain = email.rsplit("@", 1)[1]
            if is_blocked(settings, email):
                skip("blocked_by_user")
                continue
            if storage.already_contacted(sub, [email]):
                skip("already_contacted")
                continue
            if domain in contacted_domains or (candidate.get("domain") or "") in contacted_domains:
                skip("company_in_cooldown")
                continue

            subject, body = render_email(
                settings,
                company=candidate.get("company"),
                job_title=candidate.get("job_title"),
                job_source=candidate.get("job_source"),
                name=user.get("name") or identity.get("name"),
            )

            if dry_run:
                summary["sent"] += 1
                contacted_domains.add(domain)
                sent_log.append({"company": candidate.get("company"), "to": email, "subject": subject,
                                 "source_url": contact["source_url"], "found_via": how, "dry_run": True})
                continue

            if summary["sent"] and config.AUTOPILOT_DELAY_SECONDS:
                pause = config.AUTOPILOT_DELAY_SECONDS * random.uniform(0.8, 1.2)
                await asyncio.sleep(pause)

            result, err = await tools._send_one(
                access_token, identity, user,
                to=email, subject=subject, body=body,
                company=candidate.get("company"), source_url=contact["source_url"],
                include_link=True, link_name=settings.get("link_name") or None,
                attach_pdf=True, resume_format="both", pdf_cache=pdf_cache,
            )
            if err:
                skip("send_blocked")
                continue
            storage.record_sends(sub, [result])
            if result.get("success"):
                _bump_day_counter(sub)
                contacted_domains.add(domain)
                summary["sent"] += 1
                sent_log.append({"company": candidate.get("company"), "to": email, "subject": subject,
                                 "source_url": contact["source_url"], "found_via": how})
            else:
                skip("send_failed")
                if _is_auth_failure(result):
                    settings["needs_reauth"] = True
                    summary["state"] = "needs_reauth"
                    summary["reason"] = "Gmail refused the saved sign-in; the user must sign in again"
                    break
        if summary["state"] in ("needs_reauth", "time_budget"):
            break

    summary["sent_details"] = sent_log


# --- Every enabled account ----------------------------------------------------

def enabled_subs():
    subs = []
    for collection, key in storage.kv_keys():
        if collection == SETTINGS_KV:
            value, _ = storage.kv_get(SETTINGS_KV, key)
            if value and value.get("enabled") and value.get("consent_at"):
                subs.append(key)
    return sorted(subs)


async def run_all(only_sub=None, *, dry_run=False):
    subs = [only_sub] if only_sub else enabled_subs()
    tokens = {} if dry_run else await collect_refresh_tokens(subs)
    gate = asyncio.Semaphore(max(1, config.AUTOPILOT_CONCURRENCY))

    async def one(sub):
        async with gate:
            return await run_user(sub, tokens.get(sub, []), dry_run=dry_run)

    results = await asyncio.gather(*(asyncio.create_task(one(s)) for s in subs), return_exceptions=True)
    out = []
    for sub, res in zip(subs, results):
        out.append(res if isinstance(res, dict) else {"sub": sub, "state": "error", "reason": repr(res)})
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run Setu autopilot for every opted-in account.")
    parser.add_argument("--dry-run", action="store_true", help="find contacts and render emails, send nothing")
    parser.add_argument("--user", help="run for one Google account id only")
    args = parser.parse_args(argv)

    if not config.AUTOPILOT_ENABLED and not args.dry_run:
        print("AUTOPILOT_ENABLED is not true on this server; nothing to do.")
        return 2

    storage.init()
    results = asyncio.run(run_all(args.user, dry_run=args.dry_run))
    for r in results:  # counts and states only: no addresses in server logs
        print(json.dumps({k: r.get(k) for k in ("sub", "state", "sent", "goal", "tried", "skipped", "reason", "dry_run")}))
    print(f"autopilot: {len(results)} account(s), {sum(r.get('sent', 0) for r in results)} email(s)"
          + (" (dry run)" if args.dry_run else " sent"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
