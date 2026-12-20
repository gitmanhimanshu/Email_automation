"""The send gates: what must be true before an email may leave.

Everything here returns an explanation string (for the model to relay) or
None. The strings are part of the product — they tell the assistant exactly
what to ask the user for — so treat their wording as an interface.
"""
from . import config, storage


def role_of(user):
    role = (user or {}).get("role")
    return role if role in config.ROLES else None


def append_link(body, link, role):
    """Append the user's link, labelled for who they are — a resume for a job
    seeker, a job description for a recruiter. Same mechanism, different word."""
    if not link or link in body:
        return body
    label = config.ROLES.get(role, {}).get("link_label", "Link")
    return f"{body.rstrip()}\n\n{label}: {link}"


def link_problem(user):
    """Why this user can't send yet, or None.

    Only job seekers are hard-gated: an application with no resume wastes the
    send and burns the contact. A recruiter emailing a candidate, or a
    professional doing outreach, often has nothing to attach — blocking them
    would be inventing a requirement that isn't real.
    """
    role = role_of(user)
    if not role:
        return (
            "This user hasn't set a role yet. Ask them which fits — job seeker, "
            "recruiter, or professional — and call set_role. The role decides what "
            "link goes out with their emails."
        )

    spec = config.ROLES[role]
    if spec["link_required"] and not (user or {}).get("link"):
        return (
            f"No {spec['link_label'].lower()} link is saved, and this user is a "
            f"{spec['label'].lower()} — sending without one wastes the contact. "
            f"Ask them for {spec['link_hint']}, call save_link with exactly what "
            "they give you, then retry. Never invent the URL."
        )
    return None


def daily_limit_for(user):
    """Return the daily email send limit for this user's plan (Free: 10/day, Pro: 100/day)."""
    return config.daily_limit_for((user or {}).get("plan", "free"))


def plan_problem(user, sub):
    """Daily allowance check (Free: 10/day, Pro: 100/day, resetting at UTC midnight)."""
    plan = ((user or {}).get("plan") or "free").strip().lower()
    limit = config.daily_limit_for(plan)
    used_today = storage.sent_today(sub)
    if used_today < limit:
        return None

    if plan == "pro":
        return (
            f"Daily limit reached ({used_today}/{limit}). "
            f"Pro plan allows up to {limit} emails per day (resets at UTC midnight). "
            "Wait until tomorrow to protect your Gmail reputation."
        )

    return (
        f"Daily limit reached ({used_today}/{limit}). "
        f"Free plan allows up to {limit} emails per day (resets at UTC midnight). "
        f"Upgrade to Pro ({config.PRO_DAILY_SEND_LIMIT} emails/day) or wait until tomorrow."
    )
