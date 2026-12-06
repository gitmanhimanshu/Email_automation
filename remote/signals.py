"""Turning link opens into something the user can act on.

An open count on its own says nothing. The same number means different things
depending on when the mail went out and how recently it was read: four opens in
an afternoon is someone forwarding your resume around, one open a week ago is
nothing, and zero opens after five days usually means the mail never arrived
where a human would see it.

A word on honesty: an open is a *signal*, not proof. Link prefetchers and mail
gateways are filtered out in web.py, but no tracking is exact, and a person can
read an email without ever clicking the link. Everything here is phrased as
evidence to act on, never as "they definitely read it" — and the tool
description says so, so the assistant doesn't overclaim to the user either.
"""
from datetime import datetime, timezone

# Repeat opens are the strongest thing we can see: someone came back, or passed
# it on. Three is where a pattern starts rather than a coincidence.
HOT_OPENS = 3

# Opened within this window is still "live" — a follow-up now lands while the
# recipient still remembers the email.
RECENT_HOURS = 48

# Below this, silence means nothing: people don't read mail instantly.
COLD_AFTER_DAYS = 4


def _parse(value):
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def _hours_since(value):
    moment = _parse(value)
    if not moment:
        return None
    return (datetime.now(timezone.utc) - moment).total_seconds() / 3600


def classify(send, cold_after_days=COLD_AFTER_DAYS):
    """One send -> {signal, headline, action, priority}.

    priority orders a mixed list so the assistant leads with what matters.
    """
    opens = send.get("open_count") or 0
    hours_since_open = _hours_since(send.get("last_opened_at"))
    hours_since_sent = _hours_since(send.get("sent_at"))
    who = send.get("company") or send.get("to_email") or "this contact"

    if opens >= HOT_OPENS:
        recent = hours_since_open is not None and hours_since_open <= RECENT_HOURS
        return {
            "signal": "hot",
            "headline": f"{who} opened your link {opens} times",
            "action": (
                "Strong interest — following up now is well timed."
                if recent
                else "Repeated opens. Worth a follow-up if you haven't already."
            ),
            "priority": 0 if recent else 1,
        }

    if opens > 0:
        if hours_since_open is not None and hours_since_open <= RECENT_HOURS:
            return {
                "signal": "warm",
                "headline": f"{who} opened your link {_ago(hours_since_open)}",
                "action": "Recently looked at it — a short follow-up is reasonable.",
                "priority": 2,
            }
        return {
            "signal": "opened",
            "headline": f"{who} opened your link {opens}x",
            "action": "Opened, but not recently. Follow up if it's been a while.",
            "priority": 3,
        }

    if hours_since_sent is not None and hours_since_sent >= cold_after_days * 24:
        return {
            "signal": "cold",
            "headline": f"{who} — sent {_ago(hours_since_sent)}, never opened",
            "action": (
                "No opens at all. Check the address is right, or that the mail "
                "didn't land in spam. A different subject line may help."
            ),
            "priority": 4,
        }

    return {
        "signal": "waiting",
        "headline": f"{who} — sent {_ago(hours_since_sent) if hours_since_sent else 'recently'}",
        "action": "Too early to read anything into this.",
        "priority": 5,
    }


def _ago(hours):
    if hours is None:
        return "recently"
    if hours < 1:
        return "just now"
    if hours < 24:
        n = int(hours)
        return f"{n} hour{'s' if n != 1 else ''} ago"
    days = int(hours / 24)
    return f"{days} day{'s' if days != 1 else ''} ago"


def summarize(sends):
    """Classify a list of sends and order it by what deserves attention."""
    items = []
    for send in sends:
        item = dict(send)
        item.update(classify(send))
        items.append(item)

    items.sort(key=lambda i: (i["priority"], -(i.get("open_count") or 0)))

    counts = {}
    for item in items:
        counts[item["signal"]] = counts.get(item["signal"], 0) + 1

    return {
        "counts": counts,
        "needs_attention": [i for i in items if i["priority"] <= 2],
        "items": items,
    }


def _reply_subject(subject):
    text = (subject or "").strip()
    if not text:
        return "Following up"
    if text.lower().startswith("re:"):
        return text
    return f"Re: {text}"


def build_followup_plan(
    threads,
    cold_after_days=COLD_AFTER_DAYS,
    min_gap_days=3,
    max_followups=3,
    signal_filter=None,
    limit=50,
):
    """Turn conversation threads into an actionable follow-up cadence queue."""
    due_items = []
    counts = {}

    for thread in threads:
        followup_count = thread.get("followup_count") or 0
        if followup_count >= max_followups:
            continue

        last_sent_at = thread.get("last_sent_at") or thread.get("sent_at")
        hours_since_last = _hours_since(last_sent_at)
        hours_since_open = _hours_since(thread.get("last_opened_at"))

        last_sent_dt = _parse(last_sent_at)
        last_open_dt = _parse(thread.get("last_opened_at"))
        opened_after_last_send = (
            last_open_dt is not None
            and last_sent_dt is not None
            and last_open_dt > last_sent_dt
        )

        # Evaluate signal relative to the latest message in the thread so an
        # already-sent follow-up resets the cold timer.
        eval_row = dict(thread)
        eval_row["sent_at"] = last_sent_at
        sig = classify(eval_row, cold_after_days=cold_after_days)
        signal = sig["signal"]

        min_gap_hours = max(1, min_gap_days) * 24
        is_due = False
        urgency = "low"
        strategy = "same_thread_reply"
        recommendation = sig["action"]

        if signal == "hot":
            if followup_count == 0 or opened_after_last_send or (
                hours_since_last is not None and hours_since_last >= min_gap_hours
            ):
                is_due = True
                urgency = "high"
                strategy = "same_thread_reply"
                recommendation = (
                    "Strong engagement — reply in the same thread today while top of mind "
                    "using the existing Re: subject."
                )
        elif signal == "warm":
            if hours_since_last is not None and hours_since_last >= 24 and (
                followup_count == 0 or opened_after_last_send or hours_since_last >= min_gap_hours
            ):
                is_due = True
                urgency = "medium"
                strategy = "same_thread_reply"
                recommendation = (
                    "Recently opened — send a short, polite bump in the same Gmail thread."
                )
        elif signal == "opened":
            if hours_since_last is not None and hours_since_last >= min_gap_hours:
                is_due = True
                urgency = "medium"
                strategy = "same_thread_value_add"
                recommendation = (
                    "Opened earlier with no follow-up since — reply in-thread with a brief "
                    "value-add note or relevant work highlight."
                )
        elif signal == "cold":
            required_cold_hours = max(cold_after_days * 24, min_gap_hours if followup_count > 0 else 0)
            if hours_since_last is not None and hours_since_last >= required_cold_hours:
                is_due = True
                urgency = "medium"
                strategy = "change_subject_or_bump"
                if thread.get("has_tracked_link", True):
                    recommendation = (
                        f"Sent {_ago(hours_since_last)} with 0 link opens — ask the user if "
                        "they want to try a sharper subject line (or send a same-thread bump) "
                        "and double-check the address."
                    )
                else:
                    recommendation = (
                        f"Sent {_ago(hours_since_last)} (no tracked link was attached) — "
                        "worth a polite follow-up in the same thread."
                    )

        if not is_due:
            continue

        counts[signal] = counts.get(signal, 0) + 1
        if signal_filter and signal != signal_filter:
            continue

        orig_subj = thread.get("subject") or thread.get("latest_subject")
        suggested_subject = (
            _reply_subject(orig_subj)
            if strategy != "change_subject_or_bump"
            else orig_subj
        )

        due_items.append(
            {
                "send_id": thread["send_id"],
                "latest_send_id": thread.get("latest_send_id"),
                "to_email": thread["to_email"],
                "company": thread.get("company"),
                "original_subject": orig_subj,
                "suggested_subject": suggested_subject,
                "thread_id": thread.get("thread_id"),
                "can_reply_in_thread": bool(
                    thread.get("thread_id") or thread.get("rfc_message_id")
                ),
                "followup_number": followup_count + 1,
                "signal": signal,
                "urgency": urgency,
                "strategy": strategy,
                "priority": sig["priority"],
                "headline": sig["headline"],
                "recommendation": recommendation,
                "open_count": thread.get("open_count") or 0,
                "days_since_last_sent": (
                    int(hours_since_last // 24) if hours_since_last is not None else 0
                ),
                "sent_at": thread.get("sent_at"),
                "last_sent_at": last_sent_at,
                "last_opened_at": thread.get("last_opened_at"),
                "link_name": thread.get("link_name"),
            }
        )

    due_items.sort(
        key=lambda i: (
            i["priority"],
            -(i.get("open_count") or 0),
            -(i.get("days_since_last_sent") or 0),
        )
    )

    digest_parts = []
    if counts.get("hot"):
        digest_parts.append(
            f"{counts['hot']} hot (opened 3+ times — follow up in-thread today)"
        )
    if counts.get("warm"):
        digest_parts.append(
            f"{counts['warm']} warm (opened in the last 48h — good time for a short reply)"
        )
    if counts.get("opened"):
        digest_parts.append(
            f"{counts['opened']} opened earlier (due for a value-add follow-up)"
        )
    if counts.get("cold"):
        digest_parts.append(
            f"{counts['cold']} cold (sent {cold_after_days}+ days ago with 0 opens — "
            "consider changing the subject line)"
        )

    digest = (
        "; ".join(digest_parts)
        if digest_parts
        else "No follow-ups due right now — recent emails are still in the waiting window."
    )

    return {
        "total_threads_checked": len(threads),
        "total_due": sum(counts.values()),
        "counts": counts,
        "digest": digest,
        "due": due_items[: max(1, limit)],
        "waiting_or_capped": max(0, len(threads) - sum(counts.values())),
        "note": (
            "An open means the tracked link was fetched, not proof they read the email. "
            "Someone can also read an email without clicking the link."
        ),
    }
