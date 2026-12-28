"""The MCP tools - the surface the AI assistant sees.

Docstrings here are read by the model as tool descriptions, so they are
written as instructions to it. The rules the model must not be able to talk
its way around (limits, gates) live in rules.py and storage.py, not here.
"""
import asyncio
import json
import re
import secrets
import time

from fastmcp import Context

from . import attachments, config, crawler, gmail, jobs, signals, storage, verify
from .app import mcp
from .identity import current_user
from .labels import reads, writes
from .models import Application, Candidate
from .rules import append_link, daily_limit_for, link_problem, plan_problem, role_of

_LINK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _clean_link_name(name):
    """Normalised link name, or None if it is not usable as one."""
    cleaned = (name or "").strip().lower()
    return cleaned if _LINK_NAME_RE.match(cleaned) else None


def _resolve_link(user, sub, link_name):
    """(url, resolved_name, problem) for the link to attach."""
    if not link_name:
        return (user or {}).get("link"), (user or {}).get("default_link_name"), None

    cleaned = _clean_link_name(link_name)
    url = storage.get_named_link(sub, cleaned) if cleaned else None
    if url:
        return url, cleaned, None

    saved = [row["name"] for row in storage.list_links(sub)]
    return None, None, (
        f"No saved link is named {link_name!r}. "
        + (f"Saved links: {', '.join(saved)}. " if saved else "No links are saved yet. ")
        + "Ask the user which to use, or save it first with save_link."
    )


def _tracked(url):
    """(track_id, wrapped_url) - the /r/ redirect that counts link opens."""
    track_id = secrets.token_urlsafe(8)
    return track_id, f"{config.BASE_URL}/r/{track_id}"


def _clean_or_error(name):
    cleaned = _clean_link_name(name)
    if cleaned:
        return cleaned, None
    return None, (
        "Link names must be 1-32 chars of lowercase letters, numbers, '_' or '-'."
    )


def _parse_extra_data(raw):
    if not raw:
        return {}
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": str(raw)}


@mcp.tool(**reads("Get my profile and quota"))
async def get_my_profile() -> dict:
    """Who the signed-in user is, their role, links, profiles, plan, and quota.

    Call this first. Emails go out from this Gmail account, so the content must
    match this person - including LinkedIn/GitHub URLs and reason for job change
    to personalize applications.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}
    role = role_of(user)
    spec = config.ROLES.get(role, {})

    used_today = storage.sent_today(sub)
    lifetime = storage.total_sent(sub)
    plan = (user.get("plan") or "free").strip().lower()
    is_free = (plan == "free")
    daily_limit = daily_limit_for(user)
    rem_today = max(0, daily_limit - used_today)

    return {
        "email": identity["email"],
        "name": identity.get("name"),
        "role": role,
        "role_label": spec.get("label"),
        "available_roles": {k: v["label"] for k, v in config.ROLES.items()},
        "link": user.get("link"),
        "default_link_name": user.get("default_link_name"),
        "links": storage.list_links(sub),
        "link_label": spec.get("link_label"),
        "link_saved": bool(user.get("link")),
        "link_required": spec.get("link_required", False),
        "metadata": user.get("metadata") or {},
        "city": (user.get("metadata") or {}).get("city"),
        "expected_ctc": (user.get("metadata") or {}).get("expected_ctc"),
        "linkedin_url": user.get("linkedin_url"),
        "github_url": user.get("github_url"),
        "reason_for_job_change": user.get("reason_for_job_change"),
        "extra_data": _parse_extra_data(user.get("extra_data")),
        "plan": plan,
        "subscribed_at": user.get("subscribed_at"),
        "subscription_ends_at": user.get("subscription_ends_at"),
        "total_sent": lifetime,
        "free_email_limit": config.FREE_DAILY_SEND_LIMIT if is_free else None,
        "free_remaining": rem_today if is_free else None,
        "pro_email_limit": config.PRO_DAILY_SEND_LIMIT,
        "sent_last_24h": used_today,
        "daily_limit": daily_limit,
        "remaining_today": rem_today,
        "max_per_batch": config.MAX_PER_BATCH,
        "dashboard_url": config.DASHBOARD_URL,
        "setup_needed": link_problem(user) or plan_problem(user, sub),
    }


@mcp.tool(**writes("Save profile details", destructive=True))
async def set_profile_info(
    city: str | None = None,
    expected_ctc: str | None = None,
    current_ctc: str | None = None,
    notice_period: str | None = None,
    experience: str | None = None,
    phone: str | None = None,
    preferred_location: str | None = None,
    skills: str | None = None,
    custom_fields_json: str | None = None,
) -> dict:
    """Save the user's job-search facts, used to personalise their emails.

    For city, CTC, notice period, experience, phone, preferred location and
    skills. LinkedIn, GitHub and the reason for a job change go in
    `update_profile` instead.

    Only the fields you pass change; an existing value is overwritten, and
    omitted or blank fields are left as they are (so this cannot clear one).
    Every field is free text, e.g. expected_ctc "12 LPA", notice_period
    "30 days", skills "Python, FastAPI, Postgres". Use `custom_fields_json`
    for anything else, as a JSON object string: '{"portfolio": "https://..."}'.
    Save only what the user told you; never guess a value.
    """
    updates: dict[str, str] = {}
    for key, val in (
        ("city", city),
        ("expected_ctc", expected_ctc),
        ("current_ctc", current_ctc),
        ("notice_period", notice_period),
        ("experience", experience),
        ("phone", phone),
        ("preferred_location", preferred_location),
        ("skills", skills),
    ):
        if val is not None and val.strip():
            updates[key] = val.strip()

    if custom_fields_json is not None and custom_fields_json.strip():
        try:
            parsed = json.loads(custom_fields_json)
            if not isinstance(parsed, dict):
                return {"success": False, "error": "custom_fields_json must decode to a JSON object."}
            for k, v in parsed.items():
                if v is not None:
                    updates[str(k)] = v
        except json.JSONDecodeError as exc:
            return {"success": False, "error": f"Invalid JSON in custom_fields_json: {exc}"}

    if not updates:
        return {"success": False, "error": "Provide at least one profile field to update."}

    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    updated = storage.set_user_metadata(sub, updates, merge=True)
    return {
        "success": True,
        "message": f"Updated profile details ({', '.join(updates.keys())})",
        "metadata": updated,
    }


@mcp.tool(**writes("Update LinkedIn, GitHub and job details", destructive=True))
async def update_profile(
    linkedin_url: str | None = None,
    github_url: str | None = None,
    reason_for_job_change: str | None = None,
    extra_data_json: str | None = None,
) -> dict:
    """Save the user's LinkedIn URL, GitHub URL, reason for job change, or extra notes.

    Call this when the user shares one of these. City, CTC, notice period,
    experience, phone and skills go in `set_profile_info` instead.

    Only the fields you pass change: omit a field to keep it, pass an empty
    string to clear it. URLs must start with http:// or https://.
    `extra_data_json` takes a JSON object string or plain text, and replaces
    all previously saved extra data rather than merging with it.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    to_update = {}
    if linkedin_url is not None:
        cleaned = linkedin_url.strip()
        if cleaned and not cleaned.lower().startswith(("http://", "https://")):
            return {"success": False, "error": "LinkedIn URL must start with http:// or https://"}
        to_update["linkedin_url"] = cleaned or None

    if github_url is not None:
        cleaned = github_url.strip()
        if cleaned and not cleaned.lower().startswith(("http://", "https://")):
            return {"success": False, "error": "GitHub URL must start with http:// or https://"}
        to_update["github_url"] = cleaned or None

    if reason_for_job_change is not None:
        to_update["reason_for_job_change"] = reason_for_job_change.strip() or None

    if extra_data_json is not None:
        raw_extra = extra_data_json.strip()
        if not raw_extra:
            to_update["extra_data"] = None
        else:
            try:
                to_update["extra_data"] = json.loads(raw_extra)
            except json.JSONDecodeError:
                to_update["extra_data"] = {"notes": raw_extra}

    if to_update:
        storage.update_user_profile(sub, **to_update)

    user = storage.get_user(sub) or {}
    return {
        "success": True,
        "linkedin_url": user.get("linkedin_url"),
        "github_url": user.get("github_url"),
        "reason_for_job_change": user.get("reason_for_job_change"),
        "extra_data": _parse_extra_data(user.get("extra_data")),
    }


@mcp.tool(**writes("Set my role", destructive=False))
async def set_role(role: str) -> dict:
    """Set what the user does. Ask them; don't infer it from context.

    - job_seeker: applying for jobs. A resume link is required before sending.
    - recruiter: reaching out to candidates. A job description link is optional.
    - professional: general outreach. A portfolio link is optional.

    Changeable any time - a job seeker who gets hired and starts recruiting just
    calls this again.
    """
    role = role.strip().lower()
    if role not in config.ROLES:
        return {
            "success": False,
            "error": f"Unknown role {role!r}. Pick one of: {', '.join(config.ROLES)}",
        }

    _, identity = await current_user()
    storage.upsert_user(identity["sub"], identity["email"], identity.get("name"))
    storage.set_role(identity["sub"], role)
    spec = config.ROLES[role]

    return {
        "success": True,
        "role": role,
        "role_label": spec["label"],
        "link_label": spec["link_label"],
        "link_required": spec["link_required"],
        "next_step": (
            f"Ask the user for {spec['link_hint']} and call save_link."
            if spec["link_required"]
            else f"Optional: ask if they want a {spec['link_label'].lower()} link on their emails."
        ),
    }


@mcp.tool(**writes("Save a resume or portfolio link", destructive=True))
async def save_link(
    link: str,
    name: str | None = None,
    make_default: bool = False,
    description: str | None = None,
) -> dict:
    """Save a link the server can attach to emails.

    What it is depends on the role - a resume, a job description, or a
    portfolio. Ask the user for the exact URL; never invent, guess, or
    complete it. If `name` is given, it saves an additional named link the
    assistant can refer to later with `link_name` while sending.

    When the user keeps more than one resume, always set `description` to what
    that version emphasises - "backend work: Postgres, Go, queues" or "frontend:
    React, design systems". That description is what lets you pick the right one
    for a job description later, instead of guessing from a name like "resume2".
    Ask the user what a resume is for rather than inventing a description.

    IF THE USER HAS A FILE RATHER THAN A URL - they attached a PDF to this chat,
    or their resume only exists on their computer - you cannot save it here. You
    only ever receive a PDF's extracted text, never the file itself, so anything
    you reconstructed from it would be a different document with broken
    formatting going out under their name. Never attempt that. Send them to the
    dashboard instead, where they can sign in and upload the real file:
    it is listed as `dashboard_url` in get_my_profile.
    """
    url = link.strip()
    ok, detail = await verify.check_resume_link(url)
    if not ok:
        return {"success": False, "error": detail, "link": url}

    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}
    role = role_of(user)

    if name:
        cleaned, error = _clean_or_error(name)
        if error:
            return {"success": False, "error": error}
        storage.save_named_link(
            sub, cleaned, url, make_default=make_default, description=description
        )
        return {
            "success": True,
            "name": cleaned,
            "link": url,
            "is_default": bool(make_default or not user.get("link")),
            "default_link_name": (storage.get_user(sub) or {}).get("default_link_name"),
            "link_label": config.ROLES.get(role, {}).get("link_label", "Link"),
            "detail": detail,
            "links": storage.list_links(sub),
        }

    storage.save_named_link(sub, "default", url, make_default=True)
    return {
        "success": True,
        "name": "default",
        "link": url,
        "is_default": True,
        "default_link_name": "default",
        "link_label": config.ROLES.get(role, {}).get("link_label", "Link"),
        "detail": detail,
        "links": storage.list_links(sub),
    }


@mcp.tool(**reads("List saved links"))
async def list_saved_links() -> dict:
    """List the saved links for this user, with which one is the default.

    Call this before sending when the user has more than one resume. Read each
    link's `description` against the job description and pass the best match as
    `link_name` to send_application. If two look equally close, or none clearly
    fits, ask the user which to use rather than picking silently — sending the
    wrong resume is worse than asking one short question.
    """
    _, identity = await current_user()
    storage.upsert_user(identity["sub"], identity["email"], identity.get("name"))
    sub = identity["sub"]
    user = storage.get_user(sub) or {}
    return {
        "default_link_name": user.get("default_link_name"),
        "default_link": user.get("link"),
        "links": storage.list_links(sub),
    }


@mcp.tool(**writes("Choose the default link", destructive=False))
async def set_default_link(name: str) -> dict:
    """Choose which saved link goes out when a send does not name one.

    `name` is the link's exact saved name, as shown by `list_saved_links`. It
    replaces the previous default and affects future emails only. An unknown
    name changes nothing and returns the names that do exist. To use another
    link for a single email, pass `link_name` when sending instead.
    """
    cleaned, error = _clean_or_error(name)
    if error:
        return {"success": False, "error": error}

    _, identity = await current_user()
    storage.upsert_user(identity["sub"], identity["email"], identity.get("name"))
    if not storage.set_default_link(identity["sub"], cleaned):
        saved = [row["name"] for row in storage.list_links(identity["sub"])]
        return {
            "success": False,
            "error": (
                f"No saved link is named {name!r}. "
                + (f"Saved links: {', '.join(saved)}." if saved else "No links are saved yet.")
            ),
        }

    user = storage.get_user(identity["sub"]) or {}
    return {
        "success": True,
        "default_link_name": user.get("default_link_name"),
        "link": user.get("link"),
        "links": storage.list_links(identity["sub"]),
    }


@mcp.tool(**writes("Delete a saved link", destructive=True))
async def delete_link(name: str) -> dict:
    """Permanently delete one saved link. Ask the user before calling this.

    `name` is the link's exact saved name, as shown by `list_saved_links`; an
    unknown name deletes nothing and returns an error. If it was the default,
    the most recently updated remaining link becomes the default. If none is
    left, a job seeker cannot send until they save a new resume link. To only
    switch defaults, use `set_default_link`.
    """
    cleaned, error = _clean_or_error(name)
    if error:
        return {"success": False, "error": error}

    _, identity = await current_user()
    storage.upsert_user(identity["sub"], identity["email"], identity.get("name"))
    if not storage.get_named_link(identity["sub"], cleaned):
        return {"success": False, "error": f"No saved link is named {name!r}."}

    storage.delete_named_link(identity["sub"], cleaned)
    user = storage.get_user(identity["sub"]) or {}
    return {
        "success": True,
        "deleted": cleaned,
        "default_link_name": user.get("default_link_name"),
        "link": user.get("link"),
        "links": storage.list_links(identity["sub"]),
    }


async def _report(ctx, progress, total, message):
    """Stream live MCP progress + log updates to the AI client if supported."""
    if ctx is None:
        return
    try:
        await ctx.report_progress(progress=progress, total=total, message=message)
    except Exception:
        pass
    try:
        await ctx.info(message)
    except Exception:
        pass


@mcp.tool(**reads("Check email addresses", web=True))
async def verify_hr_emails(
    candidates: list[Candidate],
    ctx: Context | None = None,
) -> dict:
    """Check HR addresses before using them. Advisory - it does not block sending.

    Useful when you are unsure about an address: it confirms the domain can
    actually receive mail, and flags addresses that look constructed rather than
    found. Pass the page URL where you saw each address.

    It cannot confirm a mailbox exists, only that the domain accepts mail. Prefer
    published careers@ / jobs@ addresses over personal ones.
    """
    await _report(ctx, 0, 2, f"Verifying MX records & citations for {len(candidates)} email(s)...")
    _, identity = await current_user()

    checks = await asyncio.to_thread(
        verify.check_many, [c.model_dump() for c in candidates]
    )

    passed = [c["email"] for c in checks if c["ok"]]
    contacted = storage.already_contacted(identity["sub"], passed)
    for entry in checks:
        if entry["email"].lower() in contacted:
            entry["warnings"].append("you have already emailed this address before")
            entry["already_contacted"] = True

    usable = [c for c in checks if c["ok"] and not c.get("already_contacted")]
    await _report(
        ctx,
        2,
        2,
        f"Verified {len(checks)} address(es): {len(usable)} usable, {len(checks) - len(passed)} rejected.",
    )
    return {
        "checked": len(checks),
        "usable": len(usable),
        "rejected": len([c for c in checks if not c["ok"]]),
        "results": checks,
    }


def _check_send_gates(user, sub):
    """Return an error dict if this user cannot send right now, else None."""
    problem = link_problem(user)
    if problem:
        return {"success": False, "error": problem, "needs": "role_or_link"}

    problem = plan_problem(user, sub)
    if problem:
        plan = ((user or {}).get("plan") or "free").strip().lower()
        return {
            "success": False,
            "error": problem,
            "needs": "daily_limit" if plan == "pro" else "subscription",
        }
    return None


# --- Outreach goal loop ------------------------------------------------------
#
# The model decides when a turn is "done". Left alone it tends to stop after
# finding one or two addresses. A goal stored server-side gives every send a
# scoreboard: each send response carries `outreach_goal` with how many are
# still owed and what to do next, so the assistant keeps looping
# (search -> find -> verify -> draft -> send) until the target is met or a
# hard stop (daily quota, no more candidates) is reached.

_GOAL_KV = "outreach_goal"


def _goal_target(target, user, sub):
    """Clamp the requested target to [1, MAX] and report what quota still allows."""
    wanted = config.DEFAULT_OUTREACH_TARGET if not target else int(target)
    wanted = max(1, min(config.MAX_OUTREACH_TARGET, wanted))
    quota_left = max(0, daily_limit_for(user) - storage.sent_today(sub))
    return wanted, quota_left


def _goal_status(sub, user=None):
    """Progress against the active goal, or None if no goal is running."""
    goal, _ = storage.kv_get(_GOAL_KV, sub)
    if not goal:
        return None
    user = user if user is not None else (storage.get_user(sub) or {})
    sent, companies = storage.sent_after(sub, goal.get("baseline_send_id", 0))
    target = int(goal["target"])
    remaining = max(0, target - sent)
    quota_left = max(0, daily_limit_for(user) - storage.sent_today(sub))

    if remaining == 0:
        state = "complete"
        next_action = (
            f"Goal met: {sent}/{target} applications sent. Stop the loop, show the user "
            "a short table (company, recipient, subject) and call complete_outreach_goal."
        )
    elif quota_left == 0:
        state = "blocked_daily_limit"
        next_action = (
            f"Daily send limit reached with {sent}/{target} sent. Stop, tell the user how many "
            "went out, and that the rest can continue after UTC midnight (or on Pro)."
        )
    else:
        state = "in_progress"
        next_action = (
            f"{sent}/{target} sent - {remaining} more to go. Do NOT end your turn yet. "
            "Continue the loop: search_jobs / find_multiple_company_emails "
            f"(min_emails={remaining + 2}) for NEW companies not contacted yet, draft one "
            "tailored email per company, then send_applications. Repeat until this goal "
            "reports state='complete'."
        )
    return {
        "goal_active": state == "in_progress",
        "state": state,
        "target": target,
        "sent": sent,
        "companies_reached": companies,
        "remaining": remaining,
        "remaining_today": quota_left,
        "query": goal.get("query"),
        "location": goal.get("location"),
        "auto_send": bool(goal.get("auto_send")),
        "started_at": goal["started_at"],
        "next_action": next_action,
    }


def _with_goal(sub, user, payload):
    status = _goal_status(sub, user)
    if status:
        payload["outreach_goal"] = status
    return payload


@mcp.tool(**writes("Start an outreach goal", destructive=False, repeatable=False))
async def start_outreach_goal(
    target: int | None = None,
    query: str = "",
    location: str | None = None,
    auto_send: bool = False,
) -> dict:
    """Start a job-application loop: keep finding and sending until `target` applications go out.

    Call this as soon as the user asks you to apply to jobs or reach out to
    companies (e.g. "apply to Python backend jobs", "find HR and apply").
    - `target`: the number the user asked for. If the user did NOT give a
      number, leave it empty - Setu uses the default of 5. Never pick a
      smaller number yourself.
    - `query` / `location`: the role and place the user wants.
    - `auto_send`: true only if the user explicitly said to send / automate
      without reviewing drafts.

    After starting, loop until `outreach_goal.state` is "complete" (or a hard
    stop like "blocked_daily_limit"): search_jobs -> find_multiple_company_emails
    -> draft -> (approval unless auto_send) -> send_applications. Every send
    response includes `outreach_goal` with how many are still remaining. Do not
    end your turn while it says `goal_active: true` unless you have genuinely
    run out of new companies - then say so honestly.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}

    denied = _check_send_gates(user, sub)
    if denied:
        return denied

    wanted, quota_left = _goal_target(target, user, sub)
    if quota_left == 0:
        return {
            "success": False,
            "error": "Daily send limit already reached; the loop can start after UTC midnight.",
            "needs": "daily_limit",
        }
    effective = min(wanted, quota_left)
    goal = {
        "target": effective,
        "requested": wanted,
        "query": (query or "").strip() or None,
        "location": (location or "").strip() or None,
        "auto_send": bool(auto_send),
        "started_at": storage._now(),
        "baseline_send_id": storage.last_send_id(sub),
    }
    storage.kv_put(_GOAL_KV, sub, goal, ttl_seconds=config.OUTREACH_GOAL_TTL_SECONDS)

    note = None
    if effective < wanted:
        note = (
            f"Only {quota_left} sends left today, so this run targets {effective} "
            f"instead of {wanted}."
        )
    return {
        "success": True,
        "used_default_target": not target,
        "note": note,
        "outreach_goal": _goal_status(sub, user),
        "loop": [
            "1. search_jobs(query, location) for open roles",
            "2. find_multiple_company_emails(companies=<domains>, auto_discover_query=query, "
            "min_emails=remaining+2) - skip anyone already contacted",
            "3. Write one tailored email per company from its real job post",
            "4. Show drafts for approval (skip only if auto_send is true)",
            "5. send_applications(...) - read outreach_goal in the response",
            "6. If outreach_goal.state is 'in_progress', go back to step 1 with new companies",
        ],
    }


@mcp.tool(**reads("Get outreach progress"))
async def get_outreach_progress() -> dict:
    """Check the running outreach goal: sent vs target, how many remain, and what to do next.

    Covers only the goal begun with `start_outreach_goal`; if none is running
    it says so. For lifetime totals use `get_my_stats`.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    status = _goal_status(sub)
    if not status:
        return {
            "goal_active": False,
            "message": "No outreach goal running. Call start_outreach_goal to begin one.",
        }
    return status


@mcp.tool(**writes("End the outreach goal", destructive=False))
async def complete_outreach_goal(reason: str = "done") -> dict:
    """End the running outreach goal and return its final progress.

    Call this when the target is met, the user says stop, or no new companies
    are left. `reason` is a short free-text note echoed back in the result,
    e.g. "target met" or "user stopped" (default "done"). It only clears the
    goal: emails already sent and their history stay. Safe to call when no goal
    is running. A new goal can be started any time with `start_outreach_goal`.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    final = _goal_status(sub)
    storage.kv_delete(_GOAL_KV, sub)
    return {"success": True, "reason": reason, "final": final}


async def _send_one(
    access_token,
    identity,
    user,
    *,
    to,
    subject,
    body,
    company=None,
    source_url=None,
    include_link=True,
    link_name=None,
    attach_pdf=True,
    resume_format="both",
    pdf_path=None,
    pdf_cache=None,
    reply_to_send_id=None,
    thread_id=None,
    in_reply_to=None,
    references=None,
    parent_send_id=None,
    is_followup=False,
):
    """Prepare link/PDF/thread headers and send one email via Gmail.

    Returns (result_dict, error_dict). Exactly one is None.
    """
    sub = identity["sub"]
    role = role_of(user)

    if not (company or "").strip() and "@" in (to or ""):
        dom = to.rsplit("@", 1)[1].strip().lower()
        if dom and dom not in verify.CONSUMER_DOMAINS:
            root = dom.split(".")[0]
            if root:
                company = root.replace("-", " ").title()

    if reply_to_send_id is not None and parent_send_id is None:
        ctx = storage.get_thread_context(sub, send_id=reply_to_send_id)
        if not ctx:
            return None, {
                "success": False,
                "to": to,
                "error": f"No successful sent email found with send_id={reply_to_send_id}.",
            }
        thread_id = ctx["thread_id"]
        in_reply_to = ctx["in_reply_to"]
        references = ctx["references"]
        parent_send_id = ctx["root_send_id"]
        is_followup = True
        company = company or ctx["company"]
        source_url = source_url or ctx["source_url"]
        if link_name is None:
            link_name = ctx["link_name"]

    tracked_link = None
    track_id = None
    resolved_link_name = None
    final_body = body
    attachment_bytes = None
    attachment_filename = None
    attachment_warning = None

    should_attach_pdf = attach_pdf and (resume_format in ("both", "pdf_only"))
    should_include_link = include_link and (resume_format in ("both", "link_only"))

    target_for_pdf = pdf_path
    resolved_link = None
    if should_attach_pdf or should_include_link:
        resolved_link, resolved_link_name, problem = _resolve_link(user, sub, link_name)
        if problem:
            return None, {"success": False, "to": to, "error": problem, "needs": "link_name"}
        if resolved_link:
            if not target_for_pdf:
                target_for_pdf = resolved_link
            if should_include_link:
                track_id, wrapped_link = _tracked(resolved_link)
                tracked_link = resolved_link
                final_body = append_link(body, wrapped_link, role)

    if should_attach_pdf and target_for_pdf:
        try:
            if pdf_cache is not None:
                if target_for_pdf not in pdf_cache:
                    pdf_cache[target_for_pdf] = await attachments.fetch_pdf(
                        target_for_pdf, identity.get("name")
                    )
                pdf_bytes, filename, err = pdf_cache[target_for_pdf]
            else:
                pdf_bytes, filename, err = await attachments.fetch_pdf(
                    target_for_pdf, identity.get("name")
                )

            if pdf_bytes:
                attachment_bytes = pdf_bytes
                attachment_filename = filename
            else:
                attachment_warning = f"Could not extract PDF from link ({err})"
                if resolved_link and not tracked_link and (
                    pdf_cache is None or resume_format == "pdf_only"
                ):
                    track_id, wrapped_link = _tracked(resolved_link)
                    tracked_link = resolved_link
                    final_body = append_link(body, wrapped_link, role)
                    attachment_warning += "; fallback: resume link included in email body instead"
        except Exception as exc:
            attachment_warning = f"PDF fetch safely skipped ({exc})"
            if resolved_link and not tracked_link and (
                pdf_cache is None or resume_format == "pdf_only"
            ):
                track_id, wrapped_link = _tracked(resolved_link)
                tracked_link = resolved_link
                final_body = append_link(body, wrapped_link, role)
                attachment_warning += "; fallback: resume link included in email body instead"

    result = await asyncio.to_thread(
        gmail.send,
        access_token,
        to,
        subject,
        final_body,
        sender=identity["email"],
        attachment_bytes=attachment_bytes,
        attachment_filename=attachment_filename,
        thread_id=thread_id,
        in_reply_to=in_reply_to,
        references=references,
    )
    result.update(
        company=company,
        source_url=source_url,
        track_id=track_id,
        tracked_link=tracked_link,
        link_name=resolved_link_name,
        attached_pdf=bool(attachment_bytes),
        pdf_filename=attachment_filename if attachment_bytes else None,
        parent_send_id=parent_send_id,
        is_followup=bool(is_followup),
    )
    if attachment_warning:
        result["attachment_warning"] = attachment_warning
    return result, None


@mcp.tool(**writes("Send one email", destructive=True, repeatable=False, web=True))
async def send_application(
    to: str,
    subject: str,
    body: str,
    company: str | None = None,
    source_url: str | None = None,
    include_link: bool = True,
    link_name: str | None = None,
    attach_pdf: bool = True,
    resume_format: str = "both",
    pdf_path: str | None = None,
    reply_to_send_id: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """Send ONE email from the user's Gmail. Irreversible.

    Despite the name, this sends any email the user asks for - a job
    application, a meeting request, a follow-up, a greeting. For a job seeker
    it refuses until a resume link is saved; other roles have no such gate.

    Pass `reply_to_send_id` (from `get_followups_due` or `get_sent_history`) to
    send as a same-thread Gmail reply with `threadId`, `In-Reply-To`, and
    `References` headers automatically set.

    Resume format options:
    - `resume_format="both"` (default): includes the Drive link in the email body AND attaches the resume as a PDF file.
    - `resume_format="link_only"`: only includes the Drive link in the body (no file attachment).
    - `resume_format="pdf_only"`: attaches the resume as a PDF file without appending the Drive link text.

    If attach_pdf is True and resume_format in ("both", "pdf_only"), Setu automatically fetches the PDF from the user's saved Google Drive link (or optional `pdf_path`) and attaches it as a PDF (e.g. Resume_Himanshu_Yadav.pdf).
    """
    await _report(ctx, 0, 3, f"Checking account limits & preparing email for {to}...")
    access_token, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}

    denied = _check_send_gates(user, sub)
    if denied:
        denied.setdefault("to", to)
        return denied

    if config.VERIFY_HR_EMAILS:
        await _report(ctx, 1, 3, f"Verifying domain MX records for {to}...")
        check = await asyncio.to_thread(verify.check, to, source_url, company)
        if not check["ok"]:
            return {"success": False, "to": to, "error": "; ".join(check["reasons"])}

    await _report(ctx, 2, 3, f"Attaching resume & sending email to {to} via Gmail...")
    result, err = await _send_one(
        access_token,
        identity,
        user,
        to=to,
        subject=subject,
        body=body,
        company=company,
        source_url=source_url,
        include_link=include_link,
        link_name=link_name,
        attach_pdf=attach_pdf,
        resume_format=resume_format,
        pdf_path=pdf_path,
        reply_to_send_id=reply_to_send_id,
    )
    if err:
        return err

    storage.record_sends(sub, [result])
    await _report(
        ctx,
        3,
        3,
        f"Email sent to {to}." if result.get("success") else f"Failed to send to {to}.",
    )
    return _with_goal(sub, user, result)


@mcp.tool(**writes("Send a follow-up email", destructive=True, repeatable=False, web=True))
async def send_followup(
    body: str,
    send_id: int | None = None,
    to: str | None = None,
    subject: str | None = None,
    new_thread: bool = False,
    include_link: bool = False,
    attach_pdf: bool = False,
    link_name: str | None = None,
    resume_format: str = "both",
    ctx: Context | None = None,
) -> dict:
    """Send a follow-up email replying in the same Gmail thread. Irreversible.

    Looks up the previous sent email by `send_id` (preferred — from
    `get_followups_due` or `get_sent_history`) or `to` email address.

    By default (`new_thread=False`), it sets Gmail `threadId` along with
    `In-Reply-To` and `References` headers and defaults the subject to
    `Re: <original_subject>`, so the follow-up lands directly inside the
    existing email conversation in HR's inbox.

    For `cold` emails (sent 4+ days ago with 0 opens) where the user chooses to
    try a completely different subject line as a fresh email, pass a new
    `subject` and set `new_thread=True` — Setu will still record it as a
    follow-up in your history.

    `include_link` and `attach_pdf` default to `False` for same-thread replies
    since your resume is already in the thread above; pass `True` if sending
    with `new_thread=True` or if the user wants the resume re-attached.
    """
    if send_id is None and not (to or "").strip():
        return {
            "success": False,
            "error": "Provide `send_id` (from get_followups_due/get_sent_history) or `to` email.",
        }

    await _report(ctx, 0, 3, "Resolving original Gmail thread & Message-ID headers...")
    access_token, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}

    denied = _check_send_gates(user, sub)
    if denied:
        return denied

    ctx_thread = storage.get_thread_context(sub, send_id=send_id, to_email=to)
    if not ctx_thread:
        return {
            "success": False,
            "error": (
                "No prior successful send found to follow up on. "
                "Call get_followups_due or get_sent_history first."
            ),
        }

    target_email = ctx_thread["to_email"]
    final_subject = (subject or "").strip() or signals._reply_subject(ctx_thread["original_subject"])
    await _report(ctx, 2, 3, f"Sending follow-up #{ctx_thread['followup_count'] + 1} to {target_email}...")

    result, err = await _send_one(
        access_token,
        identity,
        user,
        to=target_email,
        subject=final_subject,
        body=body,
        company=ctx_thread["company"],
        source_url=ctx_thread["source_url"],
        include_link=include_link,
        link_name=link_name if link_name is not None else ctx_thread["link_name"],
        attach_pdf=attach_pdf,
        resume_format=resume_format,
        thread_id=None if new_thread else ctx_thread["thread_id"],
        in_reply_to=None if new_thread else ctx_thread["in_reply_to"],
        references=None if new_thread else ctx_thread["references"],
        parent_send_id=ctx_thread["root_send_id"],
        is_followup=True,
    )
    if err:
        return err

    storage.record_sends(sub, [result])
    result["replied_in_thread"] = bool(not new_thread and (ctx_thread["thread_id"] or ctx_thread["in_reply_to"]))
    result["followup_number"] = ctx_thread["followup_count"] + 1
    await _report(ctx, 3, 3, f"Follow-up sent to {target_email}.")
    return result


@mcp.tool(**writes("Send a batch of emails", destructive=True, repeatable=False, web=True))
async def send_applications(
    applications: list[Application],
    delay_seconds: int | None = None,
    include_link: bool = True,
    attach_pdf: bool = True,
    resume_format: str = "both",
    ctx: Context | None = None,
) -> dict:
    """Send a batch of emails, pausing between each. Irreversible.

    Works for any kind of email, not only applications. Pass include_link=false
    to leave the user's saved link off every message in the batch. If multiple
    links are saved, each application can name its own `link_name`, or set
    `reply_to_send_id` to send as a same-thread Gmail follow-up.

    Resume format options:
    - `resume_format="both"` (default): includes the Drive link in the email body AND attaches the resume as a PDF file.
    - `resume_format="link_only"`: only includes the Drive link in the body.
    - `resume_format="pdf_only"`: attaches the resume as a PDF file without appending the Drive link text.
    """
    if not applications:
        return {"success": False, "error": "No applications provided."}

    if len(applications) > config.MAX_PER_BATCH:
        return {
            "success": False,
            "error": (
                f"{len(applications)} exceeds the {config.MAX_PER_BATCH} per-batch limit. "
                "Send smaller batches so the user can review as they go."
            ),
        }

    total_apps = len(applications)
    await _report(ctx, 0, total_apps, f"Preparing batch of {total_apps} email(s)...")

    access_token, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}

    denied = _check_send_gates(user, sub)
    if denied:
        return denied

    plan = (user.get("plan") or "free").strip().lower()
    daily_limit = daily_limit_for(user)
    used = storage.sent_today(sub)
    remaining = max(0, daily_limit - used)

    verdict = {}
    if config.VERIFY_HR_EMAILS:
        await _report(ctx, 0, total_apps, f"Checking MX records for {total_apps} recipient(s)...")
        checks = await asyncio.to_thread(
            verify.check_many,
            [
                {"email": a.to, "source_url": a.source_url, "company": a.company}
                for a in applications
            ],
        )
        verdict = {c["email"]: c for c in checks}

    pause = config.DEFAULT_DELAY_SECONDS if delay_seconds is None else max(0, delay_seconds)
    sent, skipped = [], []
    pdf_cache = {}
    batch_start = time.monotonic()
    batch_budget_s = 70.0  # Stay safely below Cloudflare's 100s HTTP timeout

    for idx, application in enumerate(applications):
        if sent and (time.monotonic() - batch_start) >= batch_budget_s:
            for remaining_app in applications[idx:]:
                skipped.append(
                    {
                        "to": remaining_app.to,
                        "reason": (
                            "Paused cleanly to avoid HTTP proxy timeout (100s); "
                            "call send_applications again for remaining recipients."
                        ),
                    }
                )
            break

        if config.VERIFY_HR_EMAILS:
            check = verdict.get(application.to, {})
            if not check.get("ok"):
                skipped.append(
                    {
                        "to": application.to,
                        "reason": "; ".join(check.get("reasons", ["unverified"])),
                    }
                )
                continue

        succeeded_so_far = sum(1 for r in sent if r.get("success"))
        if succeeded_so_far >= remaining:
            limit_reason = (
                f"Pro plan daily limit reached ({daily_limit}/day) - resets at UTC midnight"
                if plan == "pro"
                else f"Free plan daily limit reached ({daily_limit}/day) - upgrade to Pro for {config.PRO_DAILY_SEND_LIMIT}/day"
            )
            skipped.append(
                {
                    "to": application.to,
                    "reason": limit_reason,
                }
            )
            continue

        label = f"{application.to}" + (f" ({application.company})" if application.company else "")
        await _report(ctx, idx, total_apps, f"Sending {idx + 1}/{total_apps} to {label}...")

        app_attach_pdf = application.attach_pdf if application.attach_pdf is not None else attach_pdf
        app_resume_format = application.resume_format if application.resume_format is not None else resume_format

        result, err = await _send_one(
            access_token,
            identity,
            user,
            to=application.to,
            subject=application.subject,
            body=application.body,
            company=application.company,
            source_url=application.source_url,
            include_link=include_link,
            link_name=application.link_name,
            attach_pdf=app_attach_pdf,
            resume_format=app_resume_format,
            pdf_cache=pdf_cache,
            reply_to_send_id=application.reply_to_send_id,
        )
        if err:
            skipped.append({"to": application.to, "reason": err["error"]})
            continue

        sent.append(result)

        if pause and idx < total_apps - 1:
            await _report(
                ctx,
                idx + 1,
                total_apps,
                f"Sent {idx + 1}/{total_apps}. Pacing {pause}s for Gmail deliverability...",
            )
            await asyncio.sleep(pause)

    if sent:
        storage.record_sends(sub, sent)

    succeeded = sum(1 for r in sent if r["success"])
    await _report(
        ctx,
        total_apps,
        total_apps,
        f"Batch complete: {succeeded} sent, {len(sent) - succeeded} failed, {len(skipped)} skipped.",
    )
    payload = {
        "success": True,
        "sent": succeeded,
        "failed": len(sent) - succeeded,
        "skipped": len(skipped),
        "skipped_details": skipped,
        "results": sent,
        "daily_limit": daily_limit,
        "remaining_today": max(0, remaining - succeeded),
    }
    return _with_goal(sub, user, payload)


@mcp.tool(**reads("Get sent email history"))
async def get_sent_history(limit: int = 20) -> dict:
    """List the user's individual emails sent through Setu, newest first.

    Use it to look up one email: who it went to, the subject, when, and how
    often its link was opened. Failed attempts are listed too, so check
    `success` on each entry. An entry's `id` is what `send_followup` takes as
    `send_id`. `limit` is how many to return (default 20). For totals use
    `get_my_stats`; for who opened a link use `get_link_activity`.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}
    plan = (user.get("plan") or "free").strip().lower()
    return {
        "plan": plan,
        "sent_last_24h": storage.sent_today(sub),
        "daily_limit": daily_limit_for(user),
        "entries": storage.recent_sends(sub, limit),
    }


@mcp.tool(**reads("Get my sending stats"))
async def get_my_stats() -> dict:
    """Summarise the user's sending totals and what is left of today's quota.

    Returns lifetime emails sent and failed, link opens, companies reached,
    the plan with its daily limit and remaining sends (the day resets at
    midnight UTC), and the 5 most recent emails. Call it when the user asks how
    it is going or how many emails they can still send. For the full list use
    `get_sent_history`; for the current goal use `get_outreach_progress`.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}

    history = storage.recent_sends(sub, limit=200)
    lifetime = storage.total_sent(sub)
    stats = storage.lifetime_stats(sub)
    used_today = storage.sent_today(sub)
    plan = (user.get("plan") or "free").strip().lower()
    is_free = (plan == "free")
    daily_limit = daily_limit_for(user)
    rem_today = max(0, daily_limit - used_today)

    return {
        "email": identity["email"],
        "name": identity.get("name"),
        "plan": plan,
        "total_sent": lifetime,
        "total_failed": stats["total_failed"],
        "total_opens": stats["total_opens"],
        "opened_sends": stats["opened_sends"],
        "companies_reached": stats["companies_reached"],
        "sent_last_24h": used_today,
        "daily_limit": daily_limit,
        "remaining_today": rem_today,
        "free_remaining": rem_today if is_free else None,
        "pro_email_limit": config.PRO_DAILY_SEND_LIMIT,
        "subscription_ends_at": user.get("subscription_ends_at"),
        "recent": [
            {
                "id": r.get("id"),
                "to_email": r["to_email"],
                "company": r["company"],
                "subject": r["subject"],
                "success": bool(r["success"]),
                "sent_at": r["sent_at"],
                "open_count": r.get("open_count") or 0,
                "last_opened_at": r.get("last_opened_at"),
                "link_name": r.get("link_name"),
                "thread_id": r.get("thread_id"),
                "is_followup": bool(r.get("is_followup")),
                "parent_send_id": r.get("parent_send_id"),
            }
            for r in history[:5]
        ],
    }


@mcp.tool(**reads("See who opened my links"))
async def get_link_activity(limit: int = 50) -> dict:
    """Who has been opening the links you sent, and what to do about it.

    Every link Setu sends is tracked, so this shows which recipients actually
    opened yours, how many times, and how recently — ordered so the ones worth
    acting on come first.

    Read the signals as:
      hot     — opened several times. Someone came back to it, or forwarded it.
                The best moment to follow up.
      warm    — opened in the last couple of days.
      opened  — opened, but a while ago.
      cold    — sent days ago and never opened. Usually a wrong address or a
                spam folder, not disinterest.
      waiting — sent too recently to read anything into.

    Tell the user what the numbers are and suggest the follow-up, but do not
    claim the recipient "read" or "definitely saw" anything: an open means the
    link was fetched, which is evidence, not proof. Someone can also read the
    email without ever clicking the link.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    activity = signals.summarize(storage.link_activity(sub, limit))

    return {
        "counts": activity["counts"],
        "needs_attention": [
            {
                "send_id": i.get("id"),
                "company": i.get("company"),
                "to_email": i.get("to_email"),
                "signal": i["signal"],
                "headline": i["headline"],
                "action": i["action"],
                "open_count": i.get("open_count") or 0,
                "last_opened_at": i.get("last_opened_at"),
                "sent_at": i.get("sent_at"),
            }
            for i in activity["needs_attention"]
        ],
        "all": [
            {
                "send_id": i.get("id"),
                "company": i.get("company"),
                "to_email": i.get("to_email"),
                "subject": i.get("subject"),
                "signal": i["signal"],
                "headline": i["headline"],
                "action": i["action"],
                "open_count": i.get("open_count") or 0,
                "sent_at": i.get("sent_at"),
                "last_opened_at": i.get("last_opened_at"),
            }
            for i in activity["items"]
        ],
        "note": (
            "An open means the tracked link was fetched. It is a signal, not "
            "proof that the recipient read the email."
        ),
    }


@mcp.tool(**reads("Find emails due for a follow-up"))
async def get_followups_due(
    cold_after_days: int = 4,
    min_gap_days: int = 3,
    max_followups: int = 3,
    signal_filter: str | None = None,
    limit: int = 50,
    ctx: Context | None = None,
) -> dict:
    """Find sent emails due for a follow-up, grouped by engagement signal.

    Uses Setu's open-signal cadence logic (`hot`, `warm`, `opened`, `cold`)
    evaluated per conversation thread (using `last_sent_at` and `followup_count`
    so threads you already followed up on recently won't keep reappearing):

      - `hot` / `warm` / `opened`: recommend replying in the SAME Gmail thread
        via `send_followup(send_id=...)` with the suggested `Re:` subject so HR
        sees the original email context immediately.
      - `cold` (0 opens after `cold_after_days` days): highlight how many
        companies never opened the email, and ask the user whether they want to
        follow up with a sharper subject line (`new_thread=True` or same-thread
        bump).

    Present the `digest` and actionable companies clearly to the user, ask
    whether they want to proceed (and whether to vary the subject for cold
    leads), show drafts, and then call `send_followup` or `send_applications`
    (with `reply_to_send_id`).
    """
    cleaned_filter = None
    if signal_filter:
        cleaned_filter = signal_filter.strip().lower()
        if cleaned_filter not in ("hot", "warm", "opened", "cold"):
            return {
                "success": False,
                "error": "signal_filter must be one of: hot, warm, opened, cold",
            }

    await _report(ctx, 0, 2, "Analyzing sent threads & link-open signals...")
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    threads = storage.followup_threads(sub)
    plan = signals.build_followup_plan(
        threads,
        cold_after_days=max(1, cold_after_days),
        min_gap_days=max(1, min_gap_days),
        max_followups=max(1, max_followups),
        signal_filter=cleaned_filter,
        limit=max(1, min(100, limit)),
    )
    await _report(ctx, 2, 2, f"Checked {plan['total_threads_checked']} thread(s): {plan['total_due']} follow-up(s) due.")
    return {"success": True, **plan}


def _annotate_contacted(sub, entries, email_key="email"):
    """Mark entries with `already_contacted: bool` using this user's send log."""
    addrs = [e[email_key] for e in entries if e.get(email_key)]
    contacted = storage.already_contacted(sub, addrs) if addrs else set()
    for entry in entries:
        addr = (entry.get(email_key) or "").strip().lower()
        entry["already_contacted"] = addr in contacted
    return contacted


@mcp.tool(**reads("Read a careers or job page", web=True))
async def scrape_careers_page(
    url: str,
    max_chars: int = 8000,
    ctx: Context | None = None,
) -> dict:
    """Read ONE public page: a company, careers, or job page.

    Returns that page's text. When you only need a company's hiring emails, use
    `find_company_emails`, which crawls the whole site.

    Use this instead of asking the user for external scraping plugins when
    reading a company's website, careers page, Greenhouse/Lever board, or job
    posting URL. Extracts clean page text, published email addresses (`mailto:`
    and visible/obfuscated addresses) ranked with MX checks, `already_contacted`
    flags, and discovered ATS / career links.

    Note: login-walled portals like LinkedIn/Naukri/Indeed block cloud crawlers;
    if one fails, ask the user for the company's official website/domain or to
    paste the job description text.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    async def _on_progress(done, total, msg):
        await _report(ctx, done, total, msg)

    result = await crawler.scrape_page(url, max_chars=max_chars, on_progress=_on_progress)
    if result.get("success") and result.get("emails"):
        _annotate_contacted(sub, result["emails"])
    return result


@mcp.tool(**reads("Find a company's hiring emails", web=True))
async def find_company_emails(
    company_domain: str = "",
    max_pages: int = 8,
    exhaustive: bool = False,
    ctx: Context | None = None,
) -> dict:
    """Built-in deep email finder: crawl a company's name, domain, or URL for HR/hiring contacts.

    Pass a company domain/URL (e.g. 'razorpay.com' or 'https://acme.ai') or even
    a company name ('PostHog', 'Stripe') — Setu auto-resolves names via Clearbit,
    GitHub Orgs, and DuckDuckGo when possible.

    Performs a 2-hop deep crawl using BeautifulSoup/lxml + tldextract across
    homepage, `/careers`, `/jobs`, `/contact`, `/about`, `/team`, sub-links,
    `careers.`/`jobs.` subdomains, Cloudflare-protected & JS-obfuscated emails,
    JSON-LD/Next.js RSC scripts, SPA JS bundles, `/robots.txt` + sitemaps,
    GitHub Org profiles, and Greenhouse/Lever/Ashby/Workable/SmartRecruiters/
    Recruitee/BreezyHR ATS boards.

    Returns ranked email addresses with exact `source_url` citations, MX
    verification status, `already_contacted` flags, and any ATS links found.

    Set `exhaustive=True` when the normal crawl finds no hiring/contact
    address. It then also tries Certificate-Transparency subdomains
    (careers./jobs./join.), ~40 extra career/contact paths (incl. /career,
    /vacancies and German/Spanish/French pages), JavaScript-only pages
    rendered by Jina Reader, gzipped sitemaps, job-description PDFs, job
    boards that publish the company's address (web search, if the server has a
    key), and archived copies of the site. Slower (up to ~30s per
    company). Emails with `archived: true` came from an old snapshot and may
    no longer be live: show them to the user and prefer live ones.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    async def _on_progress(done, total, msg):
        await _report(ctx, done, total, msg)

    result = await crawler.find_company_contacts(
        company_domain, max_pages=max_pages, deep=True, on_progress=_on_progress, exhaustive=exhaustive
    )
    if result.get("success") and result.get("emails"):
        _annotate_contacted(sub, result["emails"])
        await _report(
            ctx,
            len(result.get("pages_checked") or []),
            len(result.get("pages_checked") or []),
            f"Found {len(result['emails'])} email(s) across {len(result.get('pages_checked') or [])} page(s) on {result.get('domain')}.",
        )
    return result


_AGGREGATOR_DOMAINS = {
    "remotive.com", "arbeitnow.com", "remoteok.com", "jobicy.com",
    "himalayas.app", "workingnomads.com", "weworkremotely.com",
    "news.ycombinator.com", "linkedin.com", "indeed.com", "naukri.com",
    "glassdoor.com",
}


@mcp.tool(**reads("Find hiring emails at several companies", web=True))
async def find_multiple_company_emails(
    companies: list[str] | None = None,
    auto_discover_query: str = "",
    min_emails: int = 5,
    max_pages_per_company: int = 8,
    max_companies: int = 12,
    include_already_contacted: bool = False,
    exhaustive: bool = True,
    ctx: Context | None = None,
) -> dict:
    """Deep-crawl multiple companies in a loop until at least `min_emails` (default 5) verified HR/hiring emails are found.

    Use this instead of calling `find_company_emails` one-by-one when targeting
    multiple companies OR when you need at least 5 verified, uncontacted emails
    in one turn (especially useful for ChatGPT/Claude outreach batches).

    - Pass `companies` (list of domains/URLs like `["razorpay.com", "posthog.com"]`).
    - Pass `auto_discover_query` (e.g. `"Python backend"` or `"Frontend React"`)
      so if the supplied domains yield fewer than `min_emails` contacts, Setu
      automatically loops through companies from live job boards (`search_jobs`)
      and deep-crawls them wave by wave until at least `min_emails` verified,
      not-yet-contacted emails are gathered (staying within safe HTTP timeouts).
    - `exhaustive` (default true): if the target is still not met, a rescue pass
      re-crawls up to 4 companies that gave nothing, using the slower sources
      (CT-log subdomains, extra paths, JS-rendered pages, gz sitemaps, PDFs,
      web search, web archive). Emails
      flagged `archived: true` come from old snapshots; show them to the user.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    target_min = max(1, min(30, min_emails))
    max_comp = max(1, min(20, max_companies))
    started = time.monotonic()
    budget_s = 62.0

    crawled_domains: set[str] = set()
    company_reports: list[dict] = []
    unresolved: list[dict] = []
    collected: dict[str, dict] = {}
    domain_job_meta: dict[str, dict] = {}

    async def _on_progress(done, total, msg):
        await _report(ctx, done, total, msg)

    def _usable_count() -> int:
        return sum(
            1
            for e in collected.values()
            if e.get("mx_ok") and (include_already_contacted or not e.get("already_contacted"))
        )

    def _ingest_entries(entries, company_name=None, domain=None, job_title=None):
        if not entries:
            return
        _annotate_contacted(sub, entries)
        for raw in entries:
            addr = (raw.get("email") or "").strip().lower()
            if not addr:
                continue
            prev = collected.get(addr)
            candidate = {
                "email": addr,
                "company": company_name or raw.get("company") or domain,
                "domain": domain or addr.rsplit("@", 1)[1],
                "category": raw.get("category") or "other",
                "from_mailto": bool(raw.get("from_mailto")),
                "same_domain": bool(raw.get("same_domain")),
                "mx_ok": bool(raw.get("mx_ok")),
                "mx_detail": raw.get("mx_detail") or "",
                "already_contacted": bool(raw.get("already_contacted")),
                "archived": bool(raw.get("archived")),
                "source_type": raw.get("source_type"),
                "source_url": raw.get("source_url"),
                "job_title": job_title or raw.get("job_title"),
            }
            if prev is None or (candidate["mx_ok"] and not prev["mx_ok"]) or (
                candidate["from_mailto"] and not prev["from_mailto"]
            ):
                collected[addr] = candidate

    def _record_company_results(results):
        for res in results:
            dom = (res.get("domain") or "").lower()
            if dom:
                crawled_domains.add(dom.removeprefix("www."))
            meta = domain_job_meta.get(dom.removeprefix("www."), {})
            emails = res.get("emails") or []
            _ingest_entries(
                emails,
                company_name=meta.get("company") or res.get("input") or dom,
                domain=dom,
                job_title=meta.get("title"),
            )
            company_reports.append(
                {
                    "domain": dom or res.get("input"),
                    "success": bool(res.get("success")),
                    "pages_checked": len(res.get("pages_checked") or []),
                    "emails_found": len(emails),
                    "ats_links_count": len(res.get("ats_links") or []),
                    **({"error": res["error"]} if not res.get("success") and res.get("error") else {}),
                }
            )

    # Wave 0: Crawl explicitly requested companies concurrently
    if companies:
        await _report(
            ctx,
            0,
            min(len(companies), max_comp),
            f"Deep-crawling {min(len(companies), max_comp)} company site(s)...",
        )
        batch_res, bad_inputs = await crawler.crawl_companies_batch(
            companies[:max_comp],
            max_pages_per_company=max_pages_per_company,
            max_concurrency=4,
            time_budget_s=max(10.0, budget_s - (time.monotonic() - started)),
            on_progress=_on_progress,
        )
        unresolved.extend(bad_inputs)
        _record_company_results(batch_res)

    # Auto-discovery loop if target `min_emails` is not yet met
    query_clean = (auto_discover_query or "").strip()
    should_expand = _usable_count() < target_min and (query_clean or not companies)
    if should_expand and len(crawled_domains) < max_comp and (time.monotonic() - started) < budget_s:
        await _report(
            ctx,
            _usable_count(),
            target_min,
            f"Collected {_usable_count()}/{target_min} emails. Discovering more companies via job boards...",
        )
        job_data = await jobs.search_jobs(query=query_clean, limit=40)
        job_list = job_data.get("jobs") or []

        # First absorb any direct verified emails embedded in job postings
        direct_candidates = []
        extra_domains = []
        seen_extra = set(crawled_domains)

        for job in job_list:
            comp_name = job.get("company")
            comp_dom = (job.get("company_domain") or "").strip().lower().removeprefix("www.")
            if comp_dom and comp_dom not in _AGGREGATOR_DOMAINS:
                domain_job_meta.setdefault(comp_dom, {"company": comp_name, "title": job.get("title")})
            for addr in job.get("emails") or []:
                direct_candidates.append(
                    {
                        "email": addr,
                        "company": comp_name,
                        "domain": comp_dom or addr.rsplit("@", 1)[1],
                        "source_url": job.get("source_url") or job.get("apply_url"),
                        "job_title": job.get("title"),
                    }
                )
            if comp_dom and comp_dom not in seen_extra and comp_dom not in _AGGREGATOR_DOMAINS:
                seen_extra.add(comp_dom)
                extra_domains.append(comp_dom)

        if direct_candidates:
            unique_doms = {c["email"].rsplit("@", 1)[1].lower() for c in direct_candidates if "@" in c["email"]}
            mx_map = await asyncio.to_thread(
                lambda: {d: verify.domain_accepts_mail(d) for d in unique_doms}
            )
            for dc in direct_candidates:
                dom = dc["email"].rsplit("@", 1)[1].lower()
                ok, detail = mx_map.get(dom, (False, "unverified"))
                dc["mx_ok"] = ok
                dc["mx_detail"] = detail
                dc["category"] = "hiring"
                dc["same_domain"] = dom == (dc.get("domain") or "").lower()
            _ingest_entries(direct_candidates)

        # Crawl discovered company domains in waves of 4 until min_emails or budget reached
        wave_size = 4
        idx = 0
        while (
            _usable_count() < target_min
            and idx < len(extra_domains)
            and len(crawled_domains) < max_comp
            and (time.monotonic() - started) < budget_s
        ):
            slots_left = max_comp - len(crawled_domains)
            wave = extra_domains[idx : idx + min(wave_size, slots_left)]
            idx += len(wave)
            if not wave:
                break
            await _report(
                ctx,
                _usable_count(),
                target_min,
                f"Looping batch crawl ({len(wave)} companies) — {_usable_count()}/{target_min} emails found so far...",
            )
            batch_res, _ = await crawler.crawl_companies_batch(
                wave,
                max_pages_per_company=max_pages_per_company,
                max_concurrency=4,
                time_budget_s=max(8.0, budget_s - (time.monotonic() - started)),
                on_progress=_on_progress,
            )
            _record_company_results(batch_res)

    rescue_info = None
    if exhaustive and _usable_count() < target_min and (time.monotonic() - started) < budget_s - 10:
        empty_domains = [
            r["domain"]
            for r in company_reports
            if r.get("success") and not r.get("emails_found") and r.get("domain")
        ][:4]
        if empty_domains:
            await _report(
                ctx,
                _usable_count(),
                target_min,
                f"Only {_usable_count()}/{target_min} so far. Exhaustive rescue crawl of {len(empty_domains)} company site(s) "
                "(subdomains, extra paths, sitemaps, PDFs, web archive)...",
            )
            before = _usable_count()
            rescue_res, _ = await crawler.crawl_companies_batch(
                empty_domains,
                max_pages_per_company=max_pages_per_company,
                max_concurrency=4,
                time_budget_s=max(10.0, min(45.0, budget_s - (time.monotonic() - started))),
                on_progress=_on_progress,
                exhaustive=True,
            )
            for res in rescue_res:
                dom = (res.get("domain") or "").lower().removeprefix("www.")
                meta = domain_job_meta.get(dom, {})
                emails = res.get("emails") or []
                _ingest_entries(
                    emails,
                    company_name=meta.get("company") or res.get("input") or dom,
                    domain=dom,
                    job_title=meta.get("title"),
                )
                for rep in company_reports:
                    if (rep.get("domain") or "").removeprefix("www.") == dom:
                        rep["emails_found"] = len(emails)
                        rep["pages_checked"] = len(res.get("pages_checked") or [])
                        rep["exhaustive_sources"] = res.get("exhaustive_sources") or []
            rescue_info = {
                "companies_retried": len(empty_domains),
                "new_usable_emails": max(0, _usable_count() - before),
            }

    cat_rank = {"hiring": 0, "contact": 1, "other": 2}
    all_found = sorted(
        collected.values(),
        key=lambda e: (
            1 if e.get("already_contacted") else 0,
            0 if e.get("mx_ok") else 1,
            cat_rank.get(e.get("category"), 2),
            0 if e.get("from_mailto") else 1,
            e["email"],
        ),
    )
    usable_list = [
        e for e in all_found if e.get("mx_ok") and (include_already_contacted or not e.get("already_contacted"))
    ]
    target_met = len(usable_list) >= target_min

    await _report(
        ctx,
        min(len(usable_list), target_min),
        target_min,
        f"Crawl loop complete: {len(usable_list)} verified new email(s) across {len(company_reports)} company site(s).",
    )

    hint = (
        f"Collected {len(usable_list)} verified uncontacted email(s) (target {target_min} met). "
        "Draft tailored emails with each entry's `company` and `source_url` for user review before calling `send_applications`."
        if target_met
        else (
            f"Found {len(usable_list)}/{target_min} verified uncontacted email(s). "
            "Call `find_multiple_company_emails` again with more company domains OR pass `auto_discover_query='<role>'` "
            f"so Setu automatically loops through live job boards until at least {target_min} verified emails are gathered."
        )
    )

    return {
        "success": True,
        "min_emails_target": target_min,
        "target_met": target_met,
        "usable_emails_count": len(usable_list),
        "total_emails_found": len(all_found),
        "companies_crawled_count": len(company_reports),
        "companies_crawled": company_reports,
        "emails": usable_list if not include_already_contacted else all_found,
        "all_emails": all_found,
        "unresolved_inputs": unresolved,
        **({"rescue_pass": rescue_info} if rescue_info else {}),
        "next_step_hint": hint,
    }


@mcp.tool(**reads("Load recipients from a Google Sheet", web=True))
async def load_recipients_from_sheet(
    sheet_url: str,
    verify_mx: bool = True,
    limit: int = 100,
    ctx: Context | None = None,
) -> dict:
    """Load recipients directly from a public Google Sheet (free CSV import).

    The sheet must be shared as 'Anyone with the link can view' and include an
    email column; name, company, job position, resume link, and source URL
    columns are matched flexibly. Marks `already_contacted` per row and
    optionally checks domain MX records so you can review before batch sending.
    """
    await _report(ctx, 0, 3, "Fetching public Google Sheet...")
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    try:
        recipients = await crawler.fetch_public_sheet(sheet_url, limit=limit)
    except Exception as exc:
        return {"success": False, "error": str(exc)}

    _annotate_contacted(sub, recipients)

    if verify_mx:
        mx_cache = {}
        unique_domains = sorted(
            {
                r["email"].rsplit("@", 1)[1].lower()
                for r in recipients
                if "@" in r.get("email", "")
            }
        )
        await _report(
            ctx,
            2,
            3,
            f"Checking MX records for {len(unique_domains)} unique domain(s)...",
        )
        if unique_domains:
            checks = await asyncio.to_thread(
                lambda: {d: verify.domain_accepts_mail(d) for d in unique_domains}
            )
            mx_cache.update(checks)
        for row in recipients:
            addr = row.get("email", "")
            if "@" in addr:
                dom = addr.rsplit("@", 1)[1].lower()
                ok, detail = mx_cache.get(dom, (False, "unverified"))
                row["mx_ok"] = ok
                row["mx_detail"] = detail
            else:
                row["mx_ok"] = False
                row["mx_detail"] = "invalid email format"

    already_count = sum(1 for r in recipients if r.get("already_contacted"))
    await _report(
        ctx,
        3,
        3,
        f"Loaded {len(recipients)} contact(s): {len(recipients) - already_count} new, {already_count} already contacted.",
    )
    return {
        "success": True,
        "count": len(recipients),
        "new_count": len(recipients) - already_count,
        "already_contacted_count": already_count,
        "recipients": recipients,
    }


@mcp.tool(**reads("Search public job boards", web=True))
async def search_jobs(
    query: str = "",
    location: str | None = None,
    remote_only: bool = False,
    sources: list[str] | None = None,
    has_email_only: bool = False,
    limit: int = 20,
    ctx: Context | None = None,
) -> dict:
    """Built-in free job search across 8 live public boards: Remotive, Arbeitnow,
    Remote OK, HN Who is Hiring, Jobicy, Himalayas, Working Nomads, and We Work Remotely.

    Use this when the user asks to find open roles (e.g. 'find remote Python
    backend jobs' or 'search AI engineer openings') without needing external
    job plugins. Uses TTL-cached public JSON & RSS APIs with graceful fallback.

    Pass `has_email_only=True` to focus on postings that already include a
    direct published HR/founder email (especially common on Hacker News Who is
    Hiring). Otherwise, use `company_domain` or `apply_url` from each result
    with `find_company_emails`, `find_multiple_company_emails`, or
    `scrape_careers_page` to locate the real hiring address, verify it, show the
    draft to the user, and send via `send_application` (always passing `company`
    and `source_url`).
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    async def _on_progress(done, total, msg):
        await _report(ctx, done, total, msg)

    result = await jobs.search_jobs(
        query=query,
        location=location,
        remote_only=remote_only,
        sources=sources,
        has_email_only=has_email_only,
        limit=limit,
        on_progress=_on_progress,
    )
    if not result.get("success"):
        return result

    all_addrs = [
        addr
        for job in result.get("jobs") or []
        for addr in (job.get("emails") or [])
    ]
    contacted = storage.already_contacted(sub, all_addrs) if all_addrs else set()
    for job in result.get("jobs") or []:
        job_emails = job.get("emails") or []
        job["contacted_emails"] = [e for e in job_emails if e.lower() in contacted]
        job["new_emails"] = [e for e in job_emails if e.lower() not in contacted]

    result["next_step_hint"] = (
        "For jobs with `new_emails`, verify or draft directly and cite `source_url` + `company`. "
        "For jobs without a direct email, call `find_company_emails(company_domain)` or "
        "`scrape_careers_page(apply_url)`. Always credit the job board source when summarizing."
    )
    return result
