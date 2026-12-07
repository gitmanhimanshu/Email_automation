"""The MCP tools - the surface the AI assistant sees.

Docstrings here are read by the model as tool descriptions, so they are
written as instructions to it. The rules the model must not be able to talk
its way around (limits, gates) live in rules.py and storage.py, not here.
"""
import asyncio
import json
import re
import secrets

from fastmcp import Context

from . import attachments, config, crawler, gmail, jobs, signals, storage, verify
from .app import mcp
from .identity import current_user
from .models import Application, Candidate
from .rules import append_link, link_problem, plan_problem, role_of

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


@mcp.tool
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
    plan = user.get("plan", "free")
    is_free = (plan == "free")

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
        "free_remaining": max(0, config.FREE_DAILY_SEND_LIMIT - used_today) if is_free else None,
        "sent_last_24h": used_today,
        "daily_limit": config.FREE_DAILY_SEND_LIMIT if is_free else None,
        "remaining_today": max(0, config.FREE_DAILY_SEND_LIMIT - used_today) if is_free else None,
        "max_per_batch": config.MAX_PER_BATCH,
        "dashboard_url": config.DASHBOARD_URL,
        "setup_needed": link_problem(user) or plan_problem(user, sub),
    }


@mcp.tool
async def set_profile_info(details: dict) -> dict:
    """Save or update candidate/user profile details as key-value pairs.

    Use this to store details like city, expected_ctc, current_ctc,
    notice_period, experience, phone, skills, preferred_location, or any
    custom key-value pairs that help personalize outreach emails and applications.

    Args:
        details: A key-value dictionary of profile fields, e.g.
                 {"city": "Bangalore", "expected_ctc": "25 LPA", "notice_period": "30 days"}
    """
    if not isinstance(details, dict):
        return {"success": False, "error": "details must be a JSON object / key-value dictionary"}

    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    updated = storage.set_user_metadata(sub, details, merge=True)
    return {
        "success": True,
        "message": f"Updated profile details ({', '.join(details.keys())})",
        "metadata": updated,
    }


@mcp.tool
async def update_profile(
    linkedin_url: str | None = None,
    github_url: str | None = None,
    reason_for_job_change: str | None = None,
    extra_data: dict | None = None,
) -> dict:
    """Update profile details: LinkedIn URL, GitHub URL, reason for job change, or extra data.

    Call this when the user shares their LinkedIn profile, GitHub link, reason for switching jobs,
    or additional metadata/preferences to include in their outreach context.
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

    if extra_data is not None:
        to_update["extra_data"] = extra_data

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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
async def set_default_link(name: str) -> dict:
    """Choose which saved link is used by default on future sends."""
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


@mcp.tool
async def delete_link(name: str) -> dict:
    """Delete one saved link by name."""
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


@mcp.tool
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
        return {"success": False, "error": problem, "needs": "subscription"}

    if user.get("plan", "free") == "free":
        used = storage.sent_today(sub)
        if used >= config.FREE_DAILY_SEND_LIMIT:
            return {
                "success": False,
                "error": (
                    f"Daily limit reached ({used}/{config.FREE_DAILY_SEND_LIMIT}). "
                    f"Free plan allows {config.FREE_DAILY_SEND_LIMIT} emails per day. "
                    "Try tomorrow or upgrade to Pro for unlimited emails."
                ),
            }
    return None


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

    result = gmail.send(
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


@mcp.tool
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
    return result


@mcp.tool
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


@mcp.tool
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

    plan = user.get("plan", "free")
    used = storage.sent_today(sub)
    remaining = (config.FREE_DAILY_SEND_LIMIT - used) if plan == "free" else None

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

    for idx, application in enumerate(applications):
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

        if remaining is not None and len(sent) >= remaining:
            skipped.append(
                {
                    "to": application.to,
                    "reason": (
                        f"Free plan daily limit reached ({config.FREE_DAILY_SEND_LIMIT}/day) - "
                        "upgrade to Pro for unlimited emails"
                    ),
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
    return {
        "success": True,
        "sent": succeeded,
        "failed": len(sent) - succeeded,
        "skipped": len(skipped),
        "skipped_details": skipped,
        "results": sent,
        "remaining_today": max(0, remaining - succeeded) if remaining is not None else None,
    }


@mcp.tool
async def get_sent_history(limit: int = 20) -> dict:
    """The applications this user has already sent, newest first."""
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}
    plan = user.get("plan", "free")
    return {
        "plan": plan,
        "sent_last_24h": storage.sent_today(sub),
        "daily_limit": config.FREE_DAILY_SEND_LIMIT if plan == "free" else None,
        "entries": storage.recent_sends(sub, limit),
    }


@mcp.tool
async def get_my_stats() -> dict:
    """The user's numbers at a glance - call when they ask how it is going."""
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))
    user = storage.get_user(sub) or {}

    history = storage.recent_sends(sub, limit=200)
    lifetime = storage.total_sent(sub)
    stats = storage.lifetime_stats(sub)
    used_today = storage.sent_today(sub)
    plan = user.get("plan", "free")
    is_free = (plan == "free")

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
        "daily_limit": config.FREE_DAILY_SEND_LIMIT if is_free else None,
        "remaining_today": max(0, config.FREE_DAILY_SEND_LIMIT - used_today) if is_free else None,
        "free_remaining": max(0, config.FREE_DAILY_SEND_LIMIT - used_today) if is_free else None,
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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
async def scrape_careers_page(
    url: str,
    max_chars: int = 8000,
    ctx: Context | None = None,
) -> dict:
    """Built-in free crawler: read a public company, careers, or job page.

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


@mcp.tool
async def find_company_emails(
    company_domain: str = "",
    max_pages: int = 6,
    ctx: Context | None = None,
) -> dict:
    """Built-in free email finder: crawl a company's domain for HR/hiring contacts.

    Pass the company's domain or homepage URL (e.g. 'razorpay.com' or
    'https://acme.ai'). If the user did not give you a company name or domain,
    ask them which company they want to target before calling this — or if you
    only know the company name, find its official domain first.

    Setu crawls the homepage plus `/careers`, `/jobs`, `/contact`, `/about`,
    `/team` and any career links discovered on the site in parallel using a
    shared HTTP connection — no external scraping plugin needed.

    Returns ranked email addresses with exact `source_url` citations, MX
    verification status, `already_contacted` flags, and any Greenhouse/Lever/
    Ashby ATS links found.
    """
    _, identity = await current_user()
    sub = identity["sub"]
    storage.upsert_user(sub, identity["email"], identity.get("name"))

    async def _on_progress(done, total, msg):
        await _report(ctx, done, total, msg)

    result = await crawler.find_company_contacts(
        company_domain, max_pages=max_pages, on_progress=_on_progress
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


@mcp.tool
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


@mcp.tool
async def search_jobs(
    query: str = "",
    location: str | None = None,
    remote_only: bool = False,
    sources: list[str] | None = None,
    has_email_only: bool = False,
    limit: int = 20,
    ctx: Context | None = None,
) -> dict:
    """Built-in free job search across Remotive, Arbeitnow, Remote OK, and HN Who is Hiring.

    Use this when the user asks to find open roles (e.g. 'find remote Python
    backend jobs' or 'search AI engineer openings') without needing external
    job plugins. Uses TTL-cached public JSON APIs with graceful fallback.

    Pass `has_email_only=True` to focus on postings that already include a
    direct published HR/founder email (especially common on Hacker News Who is
    Hiring). Otherwise, use `company_domain` or `apply_url` from each result
    with `find_company_emails` or `scrape_careers_page` to locate the real
    hiring address, verify it, show the draft to the user, and send via
    `send_application` (always passing `company` and `source_url`).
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
