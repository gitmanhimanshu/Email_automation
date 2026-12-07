"""Built-in free web crawler and Google Sheets importer for Setu.

Uses only httpx (already in remote/requirements.txt) and the Python standard
library so the hosted Docker image stays lightweight with zero extra runtime
dependencies.
"""
import asyncio
import csv
import html
import ipaddress
import re
import socket
from html.parser import HTMLParser
from io import StringIO
from urllib.parse import unquote, urljoin, urlparse

import httpx

from . import verify

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_MAX_BYTES = 1_500_000
_MAX_REDIRECTS = 5
_FETCH_TIMEOUT = 12.0

_EMAIL_RE = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24})\b"
)

# Common anti-scraper obfuscations like "careers [at] company [dot] com"
_OBFUSCATED_RE = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._%+-]{0,63})[ \t]*"
    r"(?:\[at\]|\(at\)|[ \t]+at[ \t]+)[ \t]*"
    r"([A-Za-z0-9-]+(?:(?:[ \t]*(?:\[dot\]|\(dot\))[ \t]*|\.)[A-Za-z0-9-]+)+)\b",
    re.IGNORECASE,
)

_IGNORED_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".eot",
    ".mp4", ".webm", ".pdf", ".zip",
)

_IGNORED_DOMAINS = {
    "example.com", "example.org", "example.net", "domain.com", "email.com",
    "test.com", "sentry.io", "sentry-next.wixpress.com", "wixpress.com",
    "squarespace.com", "w3.org", "schema.org", "creativecommons.org",
    "yourdomain.com",
}

_NOISE_LOCAL_PARTS = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
    "postmaster", "bounce", "bounces", "unsubscribe", "abuse",
    "hostmaster", "webmaster", "example", "user", "name", "email",
}

_HIRING_PREFIXES = (
    "career", "careers", "job", "jobs", "talent", "hiring", "recruit",
    "recruiting", "recruitment", "hr", "people", "apply", "intern",
    "internships", "fellowship", "staffing",
)

_CONTACT_PREFIXES = (
    "founder", "founders", "hello", "hi", "team", "contact", "info",
    "connect", "office", "inquiry", "inquiries",
)

_ATS_HOSTS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "apply.workable.com": "workable",
    "jobs.smartrecruiters.com": "smartrecruiters",
    "wellfound.com": "wellfound",
}

_WALLED_PORTALS = (
    "linkedin.com", "naukri.com", "indeed.com", "glassdoor.com",
    "instahyre.com", "foundit.in",
)

_CAREER_PATH_CANDIDATES = (
    "",
    "/careers",
    "/jobs",
    "/contact",
    "/contact-us",
    "/about",
    "/about-us",
    "/team",
    "/join-us",
)

_INTERESTING_LINK_RE = re.compile(
    r"(career|job|hiring|join|recruit|talent|contact|about|team|people)",
    re.IGNORECASE,
)

# Google Sheets parsing constants (self-contained for remote/ Docker builds)
FIELD_ALIASES = {
    "email": ["email address", "hr email", "e-mail", "email", "mail"],
    "name": ["contact name", "full name", "hr name", "name"],
    "company": ["company name", "organisation", "organization", "company"],
    "job_position": ["job position", "job title", "designation", "position", "role"],
    "resume_link": ["resume link", "resume url", "cv link", "resume", "cv"],
    "source_url": ["source url", "job url", "job link", "posting url", "url", "link"],
}

_SHEET_ID_PATTERNS = [
    r"/spreadsheets/d/([a-zA-Z0-9-_]+)",
    r"key=([a-zA-Z0-9-_]+)",
]


def _is_public_ip(ip_str):
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _check_safe_url(url):
    """Validate http(s) URL and block localhost / private / metadata IPs (SSRF guard)."""
    text = (url or "").strip()
    if not text:
        return None, "URL is required."

    if not text.startswith(("http://", "https://")):
        return None, f"URL must start with http:// or https:// (got {text!r})."

    parsed = urlparse(text)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return None, "URL has no valid hostname."

    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return None, f"Blocked local/internal host: {host}"

    # Literal IP check
    try:
        ipaddress.ip_address(host)
        if not _is_public_ip(host):
            return None, f"Blocked non-public IP address: {host}"
        return text, None
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return None, f"Could not resolve host {host}: {exc}"

    if not infos:
        return None, f"Could not resolve host {host}."

    for info in infos:
        addr = info[4][0]
        if not _is_public_ip(addr):
            return None, f"Blocked non-public IP for host {host}: {addr}"

    return text, None


def _is_walled_portal(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in _WALLED_PORTALS)


async def _safe_fetch(
    url,
    *,
    accept="text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    client=None,
):
    """Fetch a public URL following redirects safely, checking SSRF on every hop."""
    current = url
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
    }

    async def _run(http_client):
        nonlocal current
        for _ in range(_MAX_REDIRECTS + 1):
            safe_url, err = await asyncio.to_thread(_check_safe_url, current)
            if err:
                return None, current, 0, {}, err

            try:
                resp = await http_client.get(safe_url, headers=headers)
            except httpx.HTTPError as exc:
                return None, safe_url, 0, {}, f"Request failed: {exc}"

            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    break
                current = urljoin(safe_url, loc)
                continue

            raw = resp.content[:_MAX_BYTES]
            content_type = resp.headers.get("content-type", "")
            charset = "utf-8"
            if "charset=" in content_type.lower():
                charset = content_type.lower().split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
            try:
                text = raw.decode(charset, errors="replace")
            except LookupError:
                text = raw.decode("utf-8", errors="replace")
            return text, str(resp.url), resp.status_code, dict(resp.headers), None

        return None, current, 0, {}, "Too many redirects."

    if client is not None:
        return await _run(client)

    async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT, follow_redirects=False) as own_client:
        return await _run(own_client)


class _PageParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting visible text, mailto:, and links."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}
    _BLOCK_TAGS = {
        "p", "div", "section", "article", "header", "footer", "main", "aside",
        "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "hr",
    }

    def __init__(self, base_url):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._skip_depth = 0
        self._in_title = False
        self.title_parts = []
        self.meta_description = ""
        self.text_parts = []
        self.mailto_emails = []
        self.links = []
        self._current_href = None
        self._current_link_text = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return

        if self._skip_depth > 0:
            return

        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            name = (attr_map.get("name") or attr_map.get("property") or "").lower()
            if name in ("description", "og:description") and not self.meta_description:
                self.meta_description = attr_map.get("content", "").strip()
        elif tag == "a":
            href = attr_map.get("href", "").strip()
            if href.lower().startswith("mailto:"):
                addr = unquote(href[7:].split("?", 1)[0]).strip()
                if addr:
                    self.mailto_emails.append(addr)
            elif href and not href.startswith(("#", "javascript:", "tel:")):
                self._current_href = urljoin(self.base_url, href)
                self._current_link_text = []

        for attr_key in ("data-email", "aria-label", "title"):
            val = attr_map.get(attr_key, "")
            if "@" in val:
                self.text_parts.append(f" {val} ")

        if tag in self._BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return

        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._current_href is not None:
            label = " ".join("".join(self._current_link_text).split()).strip()
            self.links.append((self._current_href, label))
            self._current_href = None
            self._current_link_text = []

        if tag in self._BLOCK_TAGS and self._skip_depth == 0:
            self.text_parts.append("\n")

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._current_href is not None:
            self._current_link_text.append(data)
        self.text_parts.append(data)

    def cleaned_text(self):
        raw = "".join(self.text_parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        non_empty = [line for line in lines if line]
        return "\n".join(non_empty)

    def title(self):
        return " ".join("".join(self.title_parts).split()).strip()


def _clean_email(candidate):
    addr = html.unescape((candidate or "").strip().strip(".,;:<>()[]\"'"))
    if not verify.EMAIL_RE.match(addr):
        return None
    lower = addr.lower()
    if lower.endswith(_IGNORED_EXTENSIONS):
        return None
    local, domain = lower.rsplit("@", 1)
    if domain in _IGNORED_DOMAINS:
        return None
    if local in _NOISE_LOCAL_PARTS:
        return None
    return lower


def extract_emails_from_text(text, mailto_list=None):
    """Extract and deduplicate valid emails from page text + mailto links."""
    found = {}  # lower_email -> {"email": lower_email, "from_mailto": bool}

    for raw in mailto_list or []:
        cleaned = _clean_email(raw)
        if cleaned:
            found[cleaned] = {"email": cleaned, "from_mailto": True}

    decoded_text = html.unescape(text or "")
    for match in _EMAIL_RE.finditer(decoded_text):
        cleaned = _clean_email(match.group(1))
        if cleaned and cleaned not in found:
            found[cleaned] = {"email": cleaned, "from_mailto": False}

    for match in _OBFUSCATED_RE.finditer(decoded_text):
        local = match.group(1).strip()
        dom = re.sub(r"\s*(?:\[dot\]|\(dot\))\s*", ".", match.group(2), flags=re.IGNORECASE)
        dom = re.sub(r"\s*\.\s*", ".", dom).strip()
        cleaned = _clean_email(f"{local}@{dom}")
        if cleaned and cleaned not in found:
            found[cleaned] = {"email": cleaned, "from_mailto": False}

    return list(found.values())


def _classify_email(email_addr, target_host=None, from_mailto=False):
    local, domain = email_addr.rsplit("@", 1)
    is_hiring = any(local == p or local.startswith(p) for p in _HIRING_PREFIXES)
    is_contact = any(local == p or local.startswith(p) for p in _CONTACT_PREFIXES)
    is_consumer = domain in verify.CONSUMER_DOMAINS

    same_org = False
    if target_host:
        clean_host = target_host.lower().removeprefix("www.")
        same_org = (domain == clean_host) or domain.endswith("." + clean_host) or clean_host.endswith("." + domain)

    score = 0
    if is_hiring:
        score += 50
        category = "hiring"
    elif is_contact:
        score += 25
        category = "contact"
    else:
        score += 10
        category = "other"

    if from_mailto:
        score += 15
    if same_org:
        score += 20
    if is_consumer:
        score -= 25

    return category, score, same_org


def _enrich_and_rank_emails(raw_entries, target_host=None, source_url=None):
    """Add MX verification and sort emails so real hiring addresses come first."""
    enriched = []
    for entry in raw_entries:
        addr = entry["email"]
        domain = addr.rsplit("@", 1)[1]
        mx_ok, mx_detail = verify.domain_accepts_mail(domain)
        category, score, same_org = _classify_email(
            addr, target_host=target_host, from_mailto=entry.get("from_mailto", False)
        )
        if not mx_ok:
            score -= 100

        enriched.append(
            {
                "email": addr,
                "category": category,
                "from_mailto": bool(entry.get("from_mailto")),
                "same_domain": same_org,
                "mx_ok": mx_ok,
                "mx_detail": mx_detail,
                "source_url": entry.get("source_url") or source_url,
                "_score": score,
            }
        )

    enriched.sort(key=lambda x: (-x["_score"], x["email"]))
    for item in enriched:
        item.pop("_score", None)
    return enriched


def _extract_ats_links(links):
    ats = []
    seen = set()
    career_links = []
    seen_career = set()

    for href, label in links:
        parsed = urlparse(href)
        host = (parsed.hostname or "").lower()
        clean_href = href.split("#", 1)[0]

        provider = next(
            (name for ats_host, name in _ATS_HOSTS.items() if host == ats_host or host.endswith("." + ats_host)),
            None,
        )
        if provider and clean_href not in seen:
            seen.add(clean_href)
            ats.append({"provider": provider, "url": clean_href, "label": label or provider})
        elif _INTERESTING_LINK_RE.search(clean_href + " " + label) and clean_href not in seen_career:
            seen_career.add(clean_href)
            career_links.append({"url": clean_href, "label": label})

    return ats[:15], career_links[:20]


async def _try_ats_jobs(url, client=None):
    """Fetch structured open roles if the URL points to a public Greenhouse or Lever board."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]

    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io") and parts:
        board = parts[0]
        api_url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                import json
                data = json.loads(text)
                jobs = [
                    {
                        "title": j.get("title"),
                        "location": (j.get("location") or {}).get("name"),
                        "url": j.get("absolute_url"),
                        "updated_at": j.get("updated_at"),
                    }
                    for j in (data.get("jobs") or [])[:40]
                ]
                return {"provider": "greenhouse", "board": board, "jobs": jobs}
            except Exception:
                pass

    if host == "jobs.lever.co" and parts:
        company = parts[0]
        api_url = f"https://api.lever.co/v0/postings/{company}?mode=json"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                import json
                data = json.loads(text)
                if isinstance(data, list):
                    jobs = [
                        {
                            "title": j.get("text"),
                            "location": (j.get("categories") or {}).get("location"),
                            "team": (j.get("categories") or {}).get("team"),
                            "url": j.get("hostedUrl"),
                        }
                        for j in data[:40]
                    ]
                    return {"provider": "lever", "board": company, "jobs": jobs}
            except Exception:
                pass

    return None


async def scrape_page(url, max_chars=8000, client=None, on_progress=None):
    """Fetch and parse a public webpage or ATS board for text, emails, and career links."""
    if on_progress:
        await on_progress(0, 3, f"Fetching {urlparse(url).netloc or url}...")

    ats_data = await _try_ats_jobs(url, client=client)
    body, final_url, status, headers, err = await _safe_fetch(url, client=client)

    if err:
        return {"success": False, "url": url, "error": err}

    if status in (401, 403, 429, 999) or (_is_walled_portal(final_url) and status >= 400):
        msg = f"Target returned HTTP {status}."
        if _is_walled_portal(final_url):
            msg += (
                " Job portals like LinkedIn/Naukri/Indeed block cloud crawlers with login/anti-bot walls. "
                "Ask the user for the company's official website/careers URL or to paste the job description."
            )
        return {"success": False, "url": url, "final_url": final_url, "status_code": status, "error": msg}

    if status >= 400:
        return {
            "success": False,
            "url": url,
            "final_url": final_url,
            "status_code": status,
            "error": f"Page returned HTTP {status}.",
        }

    if on_progress:
        await on_progress(1, 3, "Extracting job details, emails, and ATS links...")

    content_type = (headers.get("content-type") or "").lower()
    if "html" in content_type or "<html" in (body or "")[:500].lower():
        parser = _PageParser(final_url)
        parser.feed(body or "")
        parser.close()
        title = parser.title()
        description = parser.meta_description
        clean_text = parser.cleaned_text()
        mailto_list = parser.mailto_emails
        ats_links, career_links = _extract_ats_links(parser.links)
    else:
        title = ""
        description = ""
        clean_text = body or ""
        mailto_list = []
        ats_links, career_links = [], []

    raw_emails = extract_emails_from_text(clean_text, mailto_list=mailto_list)
    host = urlparse(final_url).hostname
    if on_progress:
        await on_progress(2, 3, f"Verifying {len(raw_emails)} discovered email(s)...")

    ranked_emails = await asyncio.to_thread(
        _enrich_and_rank_emails, raw_emails, host, final_url
    )

    if on_progress:
        await on_progress(3, 3, f"Done: found {len(ranked_emails)} email(s) on {host or url}.")

    result = {
        "success": True,
        "url": url,
        "final_url": final_url,
        "status_code": status,
        "title": title,
        "description": description,
        "emails": ranked_emails,
        "ats_links": ats_links,
        "career_links": career_links,
        "text": clean_text[: max(500, min(20000, max_chars))],
        "truncated": len(clean_text) > max(500, min(20000, max_chars)),
    }
    if ats_data:
        result["ats_jobs"] = ats_data
    return result


def _normalize_domain_or_url(value):
    raw = (value or "").strip()
    if not raw:
        return None, None, (
            "No company name or domain was provided. Ask the user which company "
            "(or company website/domain) they want to look up, then call "
            "find_company_emails with the company's domain (e.g. 'razorpay.com')."
        )
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if not parsed.hostname:
            return None, None, f"Invalid URL: {raw!r}. Ask the user for a valid company website URL."
        base = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
        return base, parsed.hostname.lower(), None
    if "." not in raw or " " in raw:
        return None, None, (
            f"Got a company name ({raw!r}) instead of a domain. Look up or ask the user "
            f"for {raw!r}'s official domain (e.g. 'company.com') or website URL, then call "
            "find_company_emails(company_domain=...) again."
        )
    host = raw.split("/", 1)[0].lower()
    return f"https://{host}", host, None


async def find_company_contacts(domain_or_url, max_pages=6, on_progress=None):
    """Crawl a company's homepage, /careers, /jobs, /contact, /about pages for emails & ATS links."""
    base_url, host, err = _normalize_domain_or_url(domain_or_url)
    if err:
        return {"success": False, "needs": "company_domain", "error": err}

    max_pages = max(1, min(10, max_pages))

    async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT, follow_redirects=False) as client:
        if on_progress:
            await on_progress(0, max_pages, f"Checking {host} homepage...")

        # Fetch homepage first so we discover custom career/contact paths (e.g. /work-with-us)
        home = await scrape_page(base_url, max_chars=4000, client=client)
        if not home.get("success") and not host.startswith("www."):
            www_url = base_url.replace(f"://{host}", f"://www.{host}", 1)
            www_home = await scrape_page(www_url, max_chars=4000, client=client)
            if www_home.get("success"):
                home = www_home
                base_url = www_url

        pages_checked = []
        all_emails = {}  # email -> entry
        ats_links = {}   # url -> entry

        def _absorb(page):
            if not page.get("success"):
                return
            pages_checked.append({"url": page["final_url"], "title": page.get("title"), "emails_found": len(page.get("emails") or [])})
            for e in page.get("emails") or []:
                addr = e["email"]
                if addr not in all_emails or (e["from_mailto"] and not all_emails[addr]["from_mailto"]):
                    all_emails[addr] = e
            for a in page.get("ats_links") or []:
                ats_links[a["url"]] = a

        _absorb(home)

        actual_base = base_url
        if home.get("final_url"):
            p = urlparse(home["final_url"])
            if p.scheme and p.netloc:
                actual_base = f"{p.scheme}://{p.netloc}".rstrip("/")

        candidate_urls = []
        seen_urls = {base_url.rstrip("/"), actual_base.rstrip("/"), (home.get("final_url") or base_url).rstrip("/")}

        # Prioritize discovered same-host career/contact links first
        base_root = host.removeprefix("www.")
        for cl in home.get("career_links") or []:
            u = cl["url"].rstrip("/")
            u_host = (urlparse(u).hostname or "").lower()
            if (u_host == base_root or u_host.endswith("." + base_root)) and u not in seen_urls:
                seen_urls.add(u)
                candidate_urls.append(u)

        for suffix in _CAREER_PATH_CANDIDATES:
            if not suffix:
                continue
            u = f"{actual_base}{suffix}"
            if u not in seen_urls:
                seen_urls.add(u)
                candidate_urls.append(u)

        to_fetch = candidate_urls[: max(0, max_pages - 1)]
        total_steps = 1 + len(to_fetch)
        if on_progress:
            await on_progress(1, total_steps, f"Crawling {len(to_fetch)} career/contact pages on {host}...")

        if to_fetch:
            sem = asyncio.Semaphore(5)
            completed = 1

            async def _limited(target):
                nonlocal completed
                res = None
                async with sem:
                    res = await scrape_page(target, max_chars=2500, client=client)
                completed += 1
                if on_progress:
                    path = urlparse(target).path or "/"
                    await on_progress(completed, total_steps, f"Checked {host}{path}")
                return res

            results = await asyncio.gather(*(_limited(u) for u in to_fetch), return_exceptions=True)
            for res in results:
                if isinstance(res, dict):
                    _absorb(res)

    if not pages_checked:
        return {
            "success": False,
            "domain": host,
            "error": home.get("error") or f"Could not reach {base_url}.",
        }

    ranked = sorted(
        all_emails.values(),
        key=lambda e: (
            0 if e["category"] == "hiring" else (1 if e["category"] == "contact" else 2),
            0 if e["mx_ok"] else 1,
            0 if e["from_mailto"] else 1,
            e["email"],
        ),
    )

    return {
        "success": True,
        "domain": host,
        "pages_checked": pages_checked,
        "emails": ranked,
        "ats_links": list(ats_links.values()),
    }


def _normalize_header(header):
    return header.strip().lower().replace("_", " ").replace("-", " ")


def _pick_column(headers, aliases):
    lookup = {_normalize_header(h): h for h in headers if h}
    for alias in aliases:
        if alias in lookup:
            return lookup[alias]
    for alias in aliases:
        for normalized, original in lookup.items():
            if alias in normalized:
                return original
    return None


def _sheet_csv_url(url):
    sheet_id = None
    for pattern in _SHEET_ID_PATTERNS:
        match = re.search(pattern, url or "")
        if match:
            sheet_id = match.group(1)
            break
    if not sheet_id:
        raise ValueError("That doesn't look like a Google Sheets URL.")
    csv_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
    gid = re.search(r"[#&]gid=([0-9]+)", url or "")
    if gid:
        csv_url += f"&gid={gid.group(1)}"
    return csv_url


async def fetch_public_sheet(sheet_url, limit=100):
    """Fetch and normalize recipients from a public Google Sheet via CSV export."""
    csv_url = _sheet_csv_url(sheet_url)
    text, _, status, headers, err = await _safe_fetch(csv_url, accept="text/csv,text/plain,*/*")
    if err:
        raise ValueError(f"Could not fetch the sheet ({err}).")
    if status >= 400:
        raise ValueError(
            f"Google Sheets returned HTTP {status}. Make sure it is shared as 'Anyone with the link can view'."
        )
    content_type = (headers.get("content-type") or "").lower()
    if "text/csv" not in content_type and "<html" in (text or "")[:300].lower():
        raise ValueError(
            "The sheet is not public (redirected to a Google sign-in page). "
            "Open it, click Share, and set 'Anyone with the link' to Viewer."
        )

    records = [
        r
        for r in csv.DictReader(StringIO(text or ""))
        if any((v or "").strip() for v in r.values())
    ]
    if not records:
        raise ValueError("The sheet is empty.")

    col_headers = list(records[0].keys())
    columns = {
        field: _pick_column(col_headers, aliases)
        for field, aliases in FIELD_ALIASES.items()
    }
    if not columns["email"]:
        raise ValueError(
            f"No email column found. Headers were: {', '.join(h for h in col_headers if h)}"
        )

    def _val(record, field):
        col = columns[field]
        return (record.get(col) or "").strip() if col else ""

    normalized = []
    for record in records:
        email = _val(record, "email")
        if not email:
            continue
        normalized.append(
            {
                "name": _val(record, "name") or "there",
                "email": email,
                "company": _val(record, "company") or "your organization",
                "job_position": _val(record, "job_position") or None,
                "resume_link": _val(record, "resume_link") or None,
                "source_url": _val(record, "source_url") or sheet_url,
            }
        )
        if len(normalized) >= max(1, min(200, limit)):
            break

    if not normalized:
        raise ValueError("No rows with an email address were found.")
    return normalized
