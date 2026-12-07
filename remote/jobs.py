"""Free public job search aggregator for Setu (Remotive, Arbeitnow, Remote OK, HN Who is Hiring).

Designed for scalability:
- Each provider has an in-memory TTL cache protected by an asyncio.Lock so
  concurrent user searches trigger at most one upstream HTTP request per TTL
  window (preventing rate-limit blocks such as Remotive's 2 req/min cap).
- Stale cache fallback ensures temporary upstream outages degrade gracefully.
- Reuses crawler._PageParser and crawler.extract_emails_from_text with zero
  duplicated HTML/email parsing logic.
"""
import asyncio
import html
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from . import crawler

_USER_AGENT = "Setu-MCP/1.0 (+https://setu.mimanasa.online)"
_TIMEOUT = 15.0

# Hosts that belong to job aggregators or ATS platforms rather than the hiring company's own domain
_AGGREGATOR_OR_ATS_HOSTS = {
    "remotive.com",
    "arbeitnow.com",
    "remoteok.com",
    "remoteok.io",
    "jobicy.com",
    "himalayas.app",
    "workingnomads.com",
    "weworkremotely.com",
    "news.ycombinator.com",
    "linkedin.com",
    "naukri.com",
    "indeed.com",
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "jobs.lever.co",
    "jobs.ashbyhq.com",
    "apply.workable.com",
    "jobs.smartrecruiters.com",
    "recruitee.com",
    "breezy.hr",
    "wellfound.com",
    "angel.co",
    "ycombinator.com",
    "workatastartup.com",
    "github.com",
    "x.com",
    "twitter.com",
}

SOURCES = {
    "remotive": {
        "label": "Remotive",
        "url": "https://remotive.com/api/remote-jobs",
        "site": "https://remotive.com",
        "ttl": 1800,  # 30m — Remotive recommends low polling frequency
    },
    "arbeitnow": {
        "label": "Arbeitnow",
        "url": "https://www.arbeitnow.com/api/job-board-api",
        "site": "https://www.arbeitnow.com",
        "ttl": 1200,  # 20m
    },
    "remoteok": {
        "label": "Remote OK",
        "url": "https://remoteok.com/api",
        "site": "https://remoteok.com",
        "ttl": 1800,  # 30m
    },
    "hn": {
        "label": "Hacker News (Who is Hiring)",
        "url": "https://hn.algolia.com/api/v1/search_by_date?tags=story&query=Ask%20HN%20Who%20is%20hiring&hitsPerPage=3",
        "site": "https://news.ycombinator.com",
        "ttl": 2700,  # 45m
    },
    "jobicy": {
        "label": "Jobicy",
        "url": "https://jobicy.com/api/v2/remote-jobs?count=50",
        "site": "https://jobicy.com",
        "ttl": 1800,  # 30m
    },
    "himalayas": {
        "label": "Himalayas",
        "url": "https://himalayas.app/jobs/api?limit=50",
        "site": "https://himalayas.app",
        "ttl": 1800,  # 30m
    },
    "workingnomads": {
        "label": "Working Nomads",
        "url": "https://www.workingnomads.com/api/exposed_jobs/",
        "site": "https://www.workingnomads.com",
        "ttl": 1800,  # 30m
    },
    "weworkremotely": {
        "label": "We Work Remotely",
        "url": "https://weworkremotely.com/remote-jobs.rss",
        "site": "https://weworkremotely.com",
        "ttl": 1800,  # 30m
    },
}

# Per-source cache: source_key -> {"expires_at": float, "fetched_at": float, "items": list[dict]}
_CACHE: dict[str, dict] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


def clear_cache():
    """Reset in-memory job cache (primarily for tests)."""
    _CACHE.clear()


def _lock_for(source):
    lock = _LOCKS.get(source)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[source] = lock
    return lock


def _domain_from_url(url):
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    if not host:
        return None
    if any(host == a or host.endswith("." + a) for a in _AGGREGATOR_OR_ATS_HOSTS):
        return None
    return host


def _domain_from_emails(emails):
    for addr in emails:
        if "@" in addr:
            dom = addr.rsplit("@", 1)[1].lower()
            if dom not in {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "proton.me", "protonmail.com", "icloud.com"}:
                return dom
    return None


def _html_to_text_and_links(raw_html, base_url):
    parser = crawler._PageParser(base_url)
    parser.feed(raw_html or "")
    parser.close()
    text = parser.cleaned_text()
    return text, parser.mailto_emails, parser.links


def _clean_snippet(text, limit=380):
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _format_salary(s_min, s_max):
    try:
        lo = int(s_min) if s_min else 0
        hi = int(s_max) if s_max else 0
    except (ValueError, TypeError):
        return None
    if lo and hi:
        return f"${lo:,} - ${hi:,}"
    if lo:
        return f"From ${lo:,}"
    if hi:
        return f"Up to ${hi:,}"
    return None


def _normalize_remotive(payload):
    jobs = []
    for j in payload.get("jobs") or []:
        url = j.get("url") or SOURCES["remotive"]["site"]
        text, mailto, links = _html_to_text_and_links(j.get("description") or "", url)
        raw_emails = crawler.extract_emails_from_text(text, mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]
        domain = _domain_from_emails(emails) or next(
            (d for href, _ in links if (d := _domain_from_url(href))), None
        )
        jobs.append(
            {
                "source": "remotive",
                "source_label": SOURCES["remotive"]["label"],
                "source_url": url,
                "apply_url": url,
                "company": (j.get("company_name") or "").strip(),
                "company_domain": domain,
                "title": (j.get("title") or "").strip(),
                "location": (j.get("candidate_required_location") or "Remote").strip(),
                "remote": True,
                "tags": [t for t in (j.get("tags") or []) if isinstance(t, str)][:8],
                "salary": (j.get("salary") or "").strip() or None,
                "posted_at": j.get("publication_date"),
                "emails": emails,
                "summary": _clean_snippet(text),
            }
        )
    return jobs


def _normalize_arbeitnow(payload):
    jobs = []
    for j in payload.get("data") or []:
        url = j.get("url") or SOURCES["arbeitnow"]["site"]
        text, mailto, links = _html_to_text_and_links(j.get("description") or "", url)
        raw_emails = crawler.extract_emails_from_text(text, mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]
        domain = _domain_from_emails(emails) or next(
            (d for href, _ in links if (d := _domain_from_url(href))), None
        )
        created = j.get("created_at")
        posted_at = (
            datetime.fromtimestamp(created, tz=timezone.utc).isoformat(timespec="seconds")
            if isinstance(created, (int, float))
            else None
        )
        jobs.append(
            {
                "source": "arbeitnow",
                "source_label": SOURCES["arbeitnow"]["label"],
                "source_url": url,
                "apply_url": url,
                "company": (j.get("company_name") or "").strip(),
                "company_domain": domain,
                "title": (j.get("title") or "").strip(),
                "location": (j.get("location") or ("Remote" if j.get("remote") else "")).strip(),
                "remote": bool(j.get("remote")),
                "tags": [t for t in (j.get("tags") or []) if isinstance(t, str)][:8],
                "salary": None,
                "posted_at": posted_at,
                "emails": emails,
                "summary": _clean_snippet(text),
            }
        )
    return jobs


def _normalize_remoteok(payload):
    jobs = []
    if not isinstance(payload, list):
        return jobs
    for j in payload:
        if not isinstance(j, dict) or not (j.get("position") and j.get("company")):
            continue
        source_url = j.get("url") or (
            f"https://remoteok.com/remote-jobs/{j['slug']}" if j.get("slug") else SOURCES["remoteok"]["site"]
        )
        apply_url = j.get("apply_url") or source_url
        text, mailto, links = _html_to_text_and_links(j.get("description") or "", source_url)
        raw_emails = crawler.extract_emails_from_text(text, mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]
        domain = (
            _domain_from_emails(emails)
            or _domain_from_url(apply_url)
            or next((d for href, _ in links if (d := _domain_from_url(href))), None)
        )
        jobs.append(
            {
                "source": "remoteok",
                "source_label": SOURCES["remoteok"]["label"],
                "source_url": source_url,
                "apply_url": apply_url,
                "company": (j.get("company") or "").strip(),
                "company_domain": domain,
                "title": (j.get("position") or "").strip(),
                "location": (j.get("location") or "Remote").strip(),
                "remote": True,
                "tags": [t for t in (j.get("tags") or []) if isinstance(t, str)][:8],
                "salary": _format_salary(j.get("salary_min"), j.get("salary_max")),
                "posted_at": j.get("date"),
                "emails": emails,
                "summary": _clean_snippet(text),
            }
        )
    return jobs


def _normalize_hn_comments(thread_title, children):
    jobs = []
    for c in children or []:
        raw_html = c.get("text") or ""
        if not raw_html:
            continue
        item_id = c.get("id")
        item_url = f"https://news.ycombinator.com/item?id={item_id}" if item_id else SOURCES["hn"]["site"]
        text, mailto, links = _html_to_text_and_links(raw_html, item_url)
        if not text:
            continue

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        first_line = lines[0] if lines else ""
        parts = [p.strip() for p in first_line.split("|") if p.strip()]

        company = parts[0][:80] if parts else (c.get("author") or "HN Company")
        # HN header convention: "Company | Role | Location | Remote/Onsite | Salary"
        role_guess = parts[1][:120] if len(parts) >= 2 else first_line[:120]
        location_guess = ""
        is_remote = "remote" in first_line.lower()
        for part in parts[1:]:
            if re.search(r"\b(remote|onsite|hybrid|sf|nyc|london|berlin|india|bangalore|us|eu|worldwide)\b", part, re.I):
                location_guess = part[:100]
                if len(parts) >= 3 and part == parts[1]:
                    role_guess = parts[2][:120]
                break

        raw_emails = crawler.extract_emails_from_text(text + "\n" + html.unescape(raw_html), mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]

        ext_links = [
            href for href, _ in links
            if href.startswith(("http://", "https://")) and "news.ycombinator.com" not in href.lower()
        ]
        apply_url = ext_links[0] if ext_links else item_url
        domain = _domain_from_emails(emails) or next(
            (d for u in ext_links if (d := _domain_from_url(u))), None
        )

        jobs.append(
            {
                "source": "hn",
                "source_label": f"{SOURCES['hn']['label']} — {thread_title}" if thread_title else SOURCES["hn"]["label"],
                "source_url": item_url,
                "apply_url": apply_url,
                "company": company,
                "company_domain": domain,
                "title": role_guess,
                "location": location_guess or ("Remote" if is_remote else "See post"),
                "remote": is_remote,
                "tags": ["hacker-news", "startup"] + (["has-email"] if emails else []),
                "salary": None,
                "posted_at": c.get("created_at"),
                "emails": emails,
                "summary": _clean_snippet(" ".join(lines[1:]) or text),
            }
        )
    return jobs


def _normalize_jobicy(payload):
    jobs = []
    for j in payload.get("jobs") or []:
        url = j.get("url") or SOURCES["jobicy"]["site"]
        raw_desc = j.get("jobDescription") or j.get("jobExcerpt") or ""
        text, mailto, links = _html_to_text_and_links(raw_desc, url)
        raw_emails = crawler.extract_emails_from_text(text, mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]
        domain = _domain_from_emails(emails) or next(
            (d for href, _ in links if (d := _domain_from_url(href))), None
        )
        tags = []
        for field in (j.get("jobIndustry"), j.get("jobType"), j.get("jobLevel")):
            if isinstance(field, list):
                tags.extend(str(x) for x in field if x)
            elif isinstance(field, str) and field:
                tags.append(field)
        jobs.append(
            {
                "source": "jobicy",
                "source_label": SOURCES["jobicy"]["label"],
                "source_url": url,
                "apply_url": url,
                "company": (j.get("companyName") or "").strip(),
                "company_domain": domain,
                "title": (j.get("jobTitle") or "").strip(),
                "location": (j.get("jobGeo") or "Remote").strip(),
                "remote": True,
                "tags": tags[:8],
                "salary": _format_salary(j.get("salaryMin"), j.get("salaryMax")),
                "posted_at": j.get("pubDate"),
                "emails": emails,
                "summary": _clean_snippet(text),
            }
        )
    return jobs


def _normalize_himalayas(payload):
    jobs = []
    for j in payload.get("jobs") or []:
        source_url = j.get("guid") or SOURCES["himalayas"]["site"]
        apply_url = j.get("applicationLink") or source_url
        text, mailto, links = _html_to_text_and_links(j.get("description") or j.get("excerpt") or "", source_url)
        raw_emails = crawler.extract_emails_from_text(text, mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]
        domain = (
            _domain_from_emails(emails)
            or _domain_from_url(apply_url)
            or next((d for href, _ in links if (d := _domain_from_url(href))), None)
        )
        locs = [str(x) for x in (j.get("locationRestrictions") or []) if x]
        tags = [str(x) for x in (j.get("categories") or []) if x][:8]
        pub = j.get("pubDate")
        posted_at = (
            datetime.fromtimestamp(pub, tz=timezone.utc).isoformat(timespec="seconds")
            if isinstance(pub, (int, float))
            else (str(pub) if pub else None)
        )
        jobs.append(
            {
                "source": "himalayas",
                "source_label": SOURCES["himalayas"]["label"],
                "source_url": source_url,
                "apply_url": apply_url,
                "company": (j.get("companyName") or "").strip(),
                "company_domain": domain,
                "title": (j.get("title") or "").strip(),
                "location": ", ".join(locs[:3]) if locs else "Remote",
                "remote": True,
                "tags": tags,
                "salary": _format_salary(j.get("minSalary"), j.get("maxSalary")),
                "posted_at": posted_at,
                "emails": emails,
                "summary": _clean_snippet(text),
            }
        )
    return jobs


def _normalize_workingnomads(payload):
    jobs = []
    if not isinstance(payload, list):
        return jobs
    for j in payload:
        if not isinstance(j, dict):
            continue
        url = j.get("url") or SOURCES["workingnomads"]["site"]
        text, mailto, links = _html_to_text_and_links(j.get("description") or "", url)
        raw_emails = crawler.extract_emails_from_text(text, mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]
        domain = _domain_from_emails(emails) or next(
            (d for href, _ in links if (d := _domain_from_url(href))), None
        )
        raw_tags = j.get("tags") or ""
        tags = (
            [t.strip() for t in raw_tags.split(",") if t.strip()]
            if isinstance(raw_tags, str)
            else ([str(t) for t in raw_tags if t] if isinstance(raw_tags, list) else [])
        )
        if j.get("category_name"):
            tags.insert(0, str(j["category_name"]))
        jobs.append(
            {
                "source": "workingnomads",
                "source_label": SOURCES["workingnomads"]["label"],
                "source_url": url,
                "apply_url": url,
                "company": (j.get("company_name") or "").strip(),
                "company_domain": domain,
                "title": (j.get("title") or "").strip(),
                "location": (j.get("location") or "Remote").strip(),
                "remote": True,
                "tags": tags[:8],
                "salary": None,
                "posted_at": j.get("pub_date"),
                "emails": emails,
                "summary": _clean_snippet(text),
            }
        )
    return jobs


def _normalize_weworkremotely_rss(rss_xml):
    jobs = []
    if not rss_xml:
        return jobs
    try:
        root = ET.fromstring(rss_xml)
    except ET.ParseError:
        return jobs
    for item in root.findall("./channel/item"):
        full_title = (item.findtext("title") or "").strip()
        if ":" in full_title:
            company_part, role_part = full_title.split(":", 1)
            company, title = company_part.strip(), role_part.strip()
        else:
            company, title = "We Work Remotely Company", full_title
        link = (item.findtext("link") or item.findtext("guid") or SOURCES["weworkremotely"]["site"]).strip()
        desc_html = item.findtext("description") or ""
        text, mailto, links = _html_to_text_and_links(desc_html, link)
        raw_emails = crawler.extract_emails_from_text(text, mailto_list=mailto)
        emails = [e["email"] for e in raw_emails]
        domain = _domain_from_emails(emails) or next(
            (d for href, _ in links if (d := _domain_from_url(href))), None
        )
        region = (item.findtext("region") or item.findtext("country") or "Remote").strip()
        skills = [s.strip() for s in (item.findtext("skills") or "").split(",") if s.strip()]
        cat = (item.findtext("category") or "").strip()
        if cat:
            skills.insert(0, cat)
        jobs.append(
            {
                "source": "weworkremotely",
                "source_label": SOURCES["weworkremotely"]["label"],
                "source_url": link,
                "apply_url": link,
                "company": company,
                "company_domain": domain,
                "title": title,
                "location": region or "Remote",
                "remote": True,
                "tags": skills[:8],
                "salary": None,
                "posted_at": (item.findtext("pubDate") or "").strip() or None,
                "emails": emails,
                "summary": _clean_snippet(text),
            }
        )
    return jobs


async def _fetch_source_raw(source, client):
    headers = {"User-Agent": _USER_AGENT, "Accept": "application/json, application/xml, text/xml, */*"}
    if source == "hn":
        r1 = await client.get(SOURCES["hn"]["url"], headers=headers)
        r1.raise_for_status()
        hits = r1.json().get("hits") or []
        if not hits:
            return []
        # Pick the newest "Who is hiring?" story (skip "Who wants to be hired?" / "Freelancer?")
        chosen = next(
            (h for h in hits if "who is hiring" in (h.get("title") or "").lower()),
            hits[0],
        )
        obj_id = chosen.get("objectID")
        if not obj_id:
            return []
        r2 = await client.get(f"https://hn.algolia.com/api/v1/items/{obj_id}", headers=headers)
        r2.raise_for_status()
        item = r2.json()
        return _normalize_hn_comments(chosen.get("title") or "", item.get("children") or [])

    resp = await client.get(SOURCES[source]["url"], headers=headers)
    resp.raise_for_status()
    if source == "weworkremotely":
        rss_text = getattr(resp, "text", None)
        if not isinstance(rss_text, str):
            raw_bytes = getattr(resp, "content", b"")
            rss_text = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, (bytes, bytearray)) else ""
        return _normalize_weworkremotely_rss(rss_text)
    payload = resp.json()
    if source == "remotive":
        return _normalize_remotive(payload)
    if source == "arbeitnow":
        return _normalize_arbeitnow(payload)
    if source == "remoteok":
        return _normalize_remoteok(payload)
    if source == "jobicy":
        return _normalize_jobicy(payload)
    if source == "himalayas":
        return _normalize_himalayas(payload)
    if source == "workingnomads":
        return _normalize_workingnomads(payload)
    return []


async def _get_source_jobs(source, client):
    now = time.monotonic()
    cached = _CACHE.get(source)
    if cached and cached["expires_at"] > now:
        return cached["items"], True, None

    async with _lock_for(source):
        # Double-check after acquiring lock so concurrent requests share one fetch
        now = time.monotonic()
        cached = _CACHE.get(source)
        if cached and cached["expires_at"] > now:
            return cached["items"], True, None

        try:
            items = await _fetch_source_raw(source, client)
            _CACHE[source] = {
                "items": items,
                "fetched_at": now,
                "expires_at": now + SOURCES[source]["ttl"],
            }
            return items, False, None
        except Exception as exc:
            if cached and cached.get("items"):
                return cached["items"], True, f"{source}: served stale cache ({exc})"
            return [], False, f"{source}: {exc}"


def _score_job(job, query_tokens, loc_tokens):
    title = (job.get("title") or "").lower()
    company = (job.get("company") or "").lower()
    tags = " ".join(job.get("tags") or []).lower()
    summary = (job.get("summary") or "").lower()
    location = (job.get("location") or "").lower()

    if query_tokens:
        haystack = f"{title} {company} {tags} {summary}"
        if not all(tok in haystack for tok in query_tokens):
            return -1

    if loc_tokens:
        loc_hay = f"{location} {'remote' if job.get('remote') else ''} {summary}"
        if not all(tok in loc_hay for tok in loc_tokens):
            return -1

    score = 0
    for tok in query_tokens:
        if tok in title:
            score += 12
        if tok in tags:
            score += 6
        if tok in company:
            score += 4
        if tok in summary:
            score += 2

    if job.get("emails"):
        score += 8  # Direct published HR/founder email is immediately actionable
    if job.get("company_domain"):
        score += 3
    if not query_tokens:
        score += 1
    return score


async def search_jobs(
    query="",
    location=None,
    remote_only=False,
    sources=None,
    has_email_only=False,
    limit=20,
    on_progress=None,
):
    """Search across free public job APIs with TTL caching and normalized output."""
    selected = []
    if sources:
        for s in sources:
            key = (s or "").strip().lower()
            if key in SOURCES and key not in selected:
                selected.append(key)
        if not selected:
            return {
                "success": False,
                "error": f"Unknown sources. Valid sources: {', '.join(SOURCES)}",
            }
    else:
        selected = list(SOURCES.keys())

    if on_progress:
        labels = ", ".join(SOURCES[s]["label"] for s in selected)
        await on_progress(0, len(selected) + 1, f"Searching public job boards ({labels})...")

    source_status = {}
    all_jobs = []
    warnings = []

    async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True) as client:
        results = await asyncio.gather(
            *(_get_source_jobs(s, client) for s in selected),
            return_exceptions=True,
        )

    for src, res in zip(selected, results):
        if isinstance(res, Exception):
            source_status[src] = {"ok": False, "count": 0, "error": str(res)}
            warnings.append(f"{src}: {res}")
            continue
        items, from_cache, warn = res
        source_status[src] = {"ok": True, "count": len(items), "cached": from_cache}
        if warn:
            warnings.append(warn)
        all_jobs.extend(items)

    if on_progress:
        await on_progress(len(selected), len(selected) + 1, f"Filtering {len(all_jobs)} job listings...")

    query_tokens = [t for t in re.split(r"[\s,]+", (query or "").strip().lower()) if t]
    loc_tokens = [t for t in re.split(r"[\s,]+", (location or "").strip().lower()) if t]

    scored = []
    seen_keys = set()
    for job in all_jobs:
        if remote_only and not job.get("remote"):
            continue
        if has_email_only and not job.get("emails"):
            continue

        score = _score_job(job, query_tokens, loc_tokens)
        if score < 0:
            continue

        dedupe_key = (
            (job.get("company") or "").strip().lower(),
            (job.get("title") or "").strip().lower(),
        )
        if dedupe_key[0] and dedupe_key[1]:
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)

        scored.append((score, job.get("posted_at") or "", job))

    scored.sort(key=lambda x: x[1], reverse=True)
    scored.sort(key=lambda x: x[0], reverse=True)
    capped = [item[2] for item in scored[: max(1, min(50, limit))]]

    if on_progress:
        await on_progress(
            len(selected) + 1,
            len(selected) + 1,
            f"Found {len(capped)} matching job(s) ({sum(1 for j in capped if j.get('emails'))} with direct email).",
        )

    return {
        "success": True,
        "query": query,
        "location": location,
        "total_matches": len(scored),
        "returned": len(capped),
        "sources": source_status,
        "attribution": {
            SOURCES[s]["label"]: SOURCES[s]["site"]
            for s in selected
            if source_status.get(s, {}).get("ok")
        },
        "warnings": warnings,
        "jobs": capped,
    }
