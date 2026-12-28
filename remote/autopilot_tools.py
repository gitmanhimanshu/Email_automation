"""MCP tools for the autopilot settings. The cron job itself lives in autopilot.py.

Turning autopilot on is an explicit, recorded choice: the user must have seen the
exact pitch and template that will go out, and must confirm they understand
emails are sent from their Gmail without asking each time.
"""
from . import autopilot, config, rules, storage
from .app import mcp
from .identity import current_user
from .labels import reads, writes

CONSENT_TEXT = (
    "Autopilot sends emails from this user's own Gmail WITHOUT asking each time. "
    "On the operator's schedule it searches fresh job postings matching their query, "
    "finds an address the company published for hiring, and sends the user's pitch and "
    "resume. It sends at most {goal} a day (never above their plan's daily limit), never "
    "twice to the same address or company, and never to anything they block. They can turn "
    "it off at any time. Show the user the preview first and only pass i_understand=true "
    "after they have clearly said yes."
)


def _summary(settings, user, sub):
    goal = autopilot.daily_goal(settings)
    return {
        "enabled": bool(settings.get("enabled")),
        "server_autopilot_enabled": config.AUTOPILOT_ENABLED,
        "query": settings.get("query"),
        "location": settings.get("location"),
        "remote_only": bool(settings.get("remote_only")),
        "daily_target": goal,
        "allowed_target_range": [config.AUTOPILOT_MIN_TARGET, config.AUTOPILOT_MAX_TARGET],
        "pitch": settings.get("pitch"),
        "subject_template": settings.get("subject_template") or autopilot.DEFAULT_SUBJECT,
        "body_template": settings.get("body_template") or autopilot.DEFAULT_BODY,
        "link_name": settings.get("link_name"),
        "blocked": settings.get("blocked") or [],
        "consent_at": settings.get("consent_at"),
        "needs_reauth": bool(settings.get("needs_reauth")),
        "sent_by_autopilot_today": autopilot.sent_by_autopilot_today(sub),
        "daily_limit_for_plan": rules.daily_limit_for(user),
        "placeholders": list(autopilot.ALLOWED_PLACEHOLDERS),
    }


def _preview(settings, user, company="Example Co", job_title="Backend Developer"):
    subject, body = autopilot.render_email(
        settings, company=company, job_title=job_title,
        job_source="Remotive", name=(user or {}).get("name"),
    )
    return {"subject": subject, "body": body}


@mcp.tool(**reads("Get autopilot settings"))
async def get_autopilot_settings() -> dict:
    """Show this user's autopilot settings and a preview of the email it would send."""
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}
    settings = autopilot.get_settings(sub)
    return {"success": True, **_summary(settings, user, sub), "preview": _preview(settings, user)}


@mcp.tool(**writes("Change autopilot settings", destructive=True, web=True))
async def set_autopilot(
    enabled: bool | None = None,
    query: str | None = None,
    location: str | None = None,
    remote_only: bool | None = None,
    daily_target: int | None = None,
    pitch: str | None = None,
    subject_template: str | None = None,
    body_template: str | None = None,
    link_name: str | None = None,
    i_understand: bool = False,
) -> dict:
    """Configure autopilot: a scheduled job that applies to fresh matching jobs for this user.

    `query` is the role to look for (e.g. "python backend"). `pitch` is 1-3 sentences
    in the user's own words about why they fit; it is inserted into every email.
    `daily_target` is clamped to 5-10 per day. Templates may use {company},
    {job_title}, {job_source}, {name} and {pitch}. Changing the pitch or templates, or
    turning autopilot on, needs i_understand=true - and only after the user has seen
    the preview and agreed. Never set it on the user's behalf without that.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}
    settings = autopilot.get_settings(sub)
    notes = []

    content_changed = False
    if query is not None:
        settings["query"] = query.strip()[:120]
    if location is not None:
        settings["location"] = location.strip()[:80] or None
    if remote_only is not None:
        settings["remote_only"] = bool(remote_only)
    if daily_target is not None:
        goal = autopilot.daily_goal({"daily_target": daily_target})
        if goal != daily_target:
            notes.append(f"daily_target {daily_target} was adjusted to {goal} (allowed {config.AUTOPILOT_MIN_TARGET}-{config.AUTOPILOT_MAX_TARGET}).")
        settings["daily_target"] = goal
    if pitch is not None:
        text = " ".join(pitch.split())
        if len(text) < 30 or len(text) > 600:
            return {"success": False, "error": "pitch must be 30-600 characters: a few sentences in the user's own words."}
        settings["pitch"] = text
        content_changed = True
    for label, value, field in (("subject_template", subject_template, "subject_template"),
                                ("body_template", body_template, "body_template")):
        if value is not None:
            problem = autopilot.template_problem(value, label)
            if problem:
                return {"success": False, "error": problem}
            settings[field] = value.strip() or None
            content_changed = True
    if link_name is not None:
        if link_name.strip():
            from . import tools
            _, resolved, problem = tools._resolve_link(user, sub, link_name)
            if problem:
                return {"success": False, "error": problem, "needs": "link_name"}
            settings["link_name"] = resolved
        else:
            settings["link_name"] = None

    turning_on = enabled is True
    if turning_on:
        problem = rules.link_problem(user)
        if problem:
            return {"success": False, "error": problem, "needs": "role_or_link"}
        if not (settings.get("query") or "").strip():
            return {"success": False, "error": "Set a `query` first (the role to look for)."}
        if len((settings.get("pitch") or "")) < 30:
            return {"success": False, "error": "Set a `pitch` first: a few sentences in the user's own words."}

    if (turning_on or (content_changed and settings.get("enabled"))) and not i_understand:
        return {
            "success": False,
            "needs": "i_understand",
            "error": CONSENT_TEXT.format(goal=autopilot.daily_goal(settings)),
            "preview": _preview(settings, user),
        }

    if enabled is not None:
        settings["enabled"] = bool(enabled)
    if (turning_on or content_changed) and i_understand and settings.get("enabled"):
        settings["consent_at"] = autopilot._utc_now().isoformat(timespec="seconds")
    if enabled is False:
        notes.append("Autopilot is off. Nothing will be sent automatically.")
    if turning_on and not config.AUTOPILOT_ENABLED:
        notes.append("Saved, but the server operator has not switched autopilot on yet, so nothing runs until they do.")

    autopilot.save_settings(sub, settings)
    return {"success": True, **_summary(settings, user, sub), "preview": _preview(settings, user), "notes": notes}


@mcp.tool(**reads("Preview an autopilot email"))
async def preview_autopilot_email(company: str = "Example Co", job_title: str = "Backend Developer") -> dict:
    """Render the exact email autopilot would send for a given company and job title."""
    _, identity = await current_user()
    sub = identity["sub"]
    user = storage.get_user(sub) or {}
    settings = autopilot.get_settings(sub)
    if not (settings.get("pitch") or "").strip():
        return {"success": False, "error": "No pitch saved yet. Call set_autopilot with a pitch first."}
    return {"success": True, **_preview(settings, user, company[:80], job_title[:80])}


@mcp.tool(**writes("Edit the autopilot block list", destructive=True))
async def autopilot_block(add: list[str] | None = None, remove: list[str] | None = None) -> dict:
    """Add or remove companies and addresses that autopilot must never email.

    `add` and `remove` are lists of domains ("acme.com") or full email
    addresses ("hr@acme.com"); pass either or both. A domain covers every
    address at exactly that domain, not its subdomains. To remove an entry,
    write it as it appears in the returned `blocked` list. The list is kept
    until changed, holds up to 500 entries, and applies to autopilot only: it
    does not stop emails the user sends from chat, or undo ones already sent.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    settings = autopilot.get_settings(sub)
    blocked = {b.lower() for b in settings.get("blocked") or []}
    for item in add or []:
        value = (item or "").strip().lower().removeprefix("http://").removeprefix("https://").removeprefix("www.").split("/")[0]
        if value:
            blocked.add(value)
    for item in remove or []:
        blocked.discard((item or "").strip().lower())
    settings["blocked"] = sorted(blocked)[:500]
    autopilot.save_settings(sub, settings)
    return {"success": True, "blocked": settings["blocked"]}


@mcp.tool(**reads("Get the autopilot report"))
async def get_autopilot_report() -> dict:
    """Report what autopilot did in its most recent runs.

    Shows, for each of the last 5 runs, how many emails went out, to which
    companies, and why others were skipped, plus the current settings. Covers
    autopilot only; use `get_sent_history` to look up individual emails.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    user = storage.get_user(sub) or {}
    settings = autopilot.get_settings(sub)
    return {
        "success": True,
        **_summary(settings, user, sub),
        "last_state": settings.get("last_state"),
        "last_runs": settings.get("last_runs") or [],
    }
