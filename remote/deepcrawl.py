"""Exhaustive-mode sources for the HR email crawler.

The normal crawl (crawler.find_company_contacts) covers a company's homepage,
its obvious careers/contact pages, SPA bundles, ATS boards and GitHub. When that
still finds no hiring or contact address, `exhaustive=True` runs the slower,
wider sources defined here:

    discover_subdomains   Certificate Transparency logs (CertSpotter, falling
                          back to crt.sh) + verified DNS guesses for
                          careers./jobs./join./talent. hosts
    mine_rendered         JavaScript-only pages rendered by Jina Reader
                          (r.jina.ai), incl. links hidden in JS menus
    search_mentions       pages elsewhere on the web that publish an
                          @company address (Tavily API; only with a key)
    extended_paths        ~40 extra career/contact URLs, incl. /career,
                          /vacancies, /karriere, /impressum, /humans.txt
    deep_sitemap_urls     sitemap.xml, .xml.gz, nested sitemap indexes
    mine_pdfs             job-description / policy PDFs (pypdf: text + mailto links)
    mine_wayback          archived copies of career/contact pages (Internet Archive
                          availability API: fast, no regex scan)
    normalize_obfuscation / decode_hidden_emails
                          "jobs {at} acme (dot) com", full-width @, \\u0040,
                          String.fromCharCode(...), reversed text

Rules kept from the rest of the crawler: only addresses that are literally
published are returned, each with the URL they came from; nothing is guessed
from a naming pattern; every request goes through crawler._safe_fetch(_raw), so
the SSRF checks apply; failures are swallowed so one dead source never ends a
crawl. Addresses recovered from an archive are flagged `archived` so the model
shows them to the user before sending.

Third-party services (all free; keys optional and only raise limits):
    Jina Reader   r.jina.ai              keyless: 20 req/min per IP; JINA_API_KEY raises it
    CertSpotter   api.certspotter.com    keyless with a small hourly quota; CERTSPOTTER_API_KEY
    crt.sh        crt.sh                 keyless, slow; fallback only
    Archive       archive.org            keyless
    Tavily        api.tavily.com         needs TAVILY_API_KEY (free monthly credits)
Only public company URLs and domain names are sent to them, never user data.
Common Crawl was evaluated and left out: its index server returned 502/504
on most real queries, too unreliable for an interactive 30-second budget.

This module imports `crawler` lazily because crawler imports this module.
"""
import asyncio
import gzip
import io
import os
import random
import re
import string
import time
from collections import deque
from urllib.parse import urlparse

from . import verify

try:  # optional: without it PDFs are simply skipped
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None

try:
    import dns.resolver as _dns_resolver
except ImportError:  # pragma: no cover
    _dns_resolver = None

JINA_API_KEY = os.getenv("JINA_API_KEY", "").strip()
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
CERTSPOTTER_API_KEY = os.getenv("CERTSPOTTER_API_KEY", "").strip()


class _RateWindow:
    """At most `limit` events per `seconds`, per process. Keeps us inside free quotas."""

    def __init__(self, limit, seconds):
        self.limit = limit
        self.seconds = seconds
        self._hits = deque()

    def allow(self):
        now = time.monotonic()
        while self._hits and self._hits[0] < now - self.seconds:
            self._hits.popleft()
        if len(self._hits) >= self.limit:
            return False
        self._hits.append(now)
        return True


# Jina allows 20/min without a key; stay under it since every company shares our IP.
_JINA_WINDOW = _RateWindow(limit=100 if JINA_API_KEY else 15, seconds=60)
_TAVILY_WINDOW = _RateWindow(limit=20, seconds=60)


def web_search_enabled():
    return bool(TAVILY_API_KEY)


# One company's whole exhaustive stage may not run longer than this.
EXHAUSTIVE_TIMEOUT_S = 28.0

_MAX_PDF_BYTES = 3_000_000
_MAX_PDF_PAGES = 20
_MAX_GZ_BYTES = 3_000_000

KNOWN_TLDS = {
    "com", "org", "net", "io", "co", "in", "ai", "dev", "app", "us", "uk", "de",
    "fr", "es", "it", "nl", "ca", "au", "sg", "ae", "edu", "gov", "info", "biz",
    "xyz", "tech", "online", "site", "cloud", "pro", "me", "tv", "cc", "eu", "jp",
    "kr", "cn", "br", "mx", "ru", "za", "se", "no", "dk", "fi", "pl", "ch", "at",
    "be", "ie", "nz", "id", "ph", "my", "vn", "th", "pk", "bd", "lk", "np",
}

# --- obfuscation ----------------------------------------------------------

_AT_TOKEN = re.compile(
    r"\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|<\s*at\s*>"
    r"|\[\s*@\s*\]|\(\s*@\s*\)|\{\s*@\s*\})\s*",
    re.IGNORECASE,
)
_DOT_TOKEN = re.compile(
    r"\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|<\s*dot\s*>)\s*",
    re.IGNORECASE,
)
_ESCAPED_AT = re.compile(r"\\u0040|\\x40|&#0*64;|&#x0*40;|&commat;|%40", re.IGNORECASE)
# "name at domain dot com" in plain words (needs both words, so prose is safe)
_WORDS_EMAIL = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._%+-]{1,40})\s+at\s+"
    r"([A-Za-z0-9-]{2,40}(?:\s+dot\s+[A-Za-z0-9-]{2,24})+)\b",
    re.IGNORECASE,
)
# Spaces on BOTH sides of the "@" are required: "an @stripe.com email address" is
# prose mentioning a domain, not the address an@stripe.com.
_SPACED_AT = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._%+-]{1,40})[ \t]+@[ \t]+([A-Za-z0-9-]{2,40}(?:\s*\.\s*[A-Za-z0-9-]{2,24})*)\s*\.\s*([A-Za-z]{2,24})\b"
)
_DOMAIN_WORD_DOT = re.compile(r"@([A-Za-z0-9-]{2,40})\s+dot\s+([A-Za-z]{2,24})\b", re.IGNORECASE)
_PROSE_WORDS = {
    "this", "that", "the", "our", "your", "my", "his", "her", "their", "these", "those",
    "it", "its", "a", "an", "and", "or", "of", "for", "to", "in", "on", "home", "work",
    "office", "night", "time", "once", "least", "most", "all", "any", "some",
}
_CHARCODE_RE = re.compile(r"String\.fromCharCode\(\s*((?:\d{1,3}\s*,\s*)*\d{1,3})\s*\)")
_REVERSED_TOKEN = re.compile(r"[A-Za-z0-9._%+-]{3,100}@[A-Za-z0-9-]{2,40}(?![A-Za-z0-9.-])")


def normalize_obfuscation(text):
    """Rewrite common obfuscations of '@' and '.' so the normal email regex sees them."""
    if not text:
        return text
    t = text.replace("＠", "@").replace("﹫", "@")
    t = _ESCAPED_AT.sub("@", t)
    t = _AT_TOKEN.sub("@", t)
    t = _DOT_TOKEN.sub(".", t)
    def _words(m):
        # Plain-words form is easy to hit by accident in prose ("look at this dot
        # and that"), so it needs a real TLD and a domain that is not a stop word.
        labels = re.split(r"\s+dot\s+", m.group(2), flags=re.IGNORECASE)
        if labels[-1].lower() not in KNOWN_TLDS or labels[0].lower() in _PROSE_WORDS:
            return m.group(0)
        return f"{m.group(1)}@" + ".".join(labels)

    t = _WORDS_EMAIL.sub(_words, t)
    t = _DOMAIN_WORD_DOT.sub(r"@\1.\2", t)

    def _spaced(m):
        # Only accept when the final label is a real TLD: "meet @ home . Then" stays prose.
        if m.group(3).lower() not in KNOWN_TLDS:
            return m.group(0)
        middle = re.sub(r"\s*\.\s*", ".", m.group(2))
        return f"{m.group(1)}@{middle}.{m.group(3)}"

    return _SPACED_AT.sub(_spaced, t)


def decode_hidden_emails(text):
    """Addresses hidden in String.fromCharCode(...) calls or written backwards.

    Returns candidate strings; the caller still validates them.
    """
    out = []
    for m in _CHARCODE_RE.finditer(text or ""):
        try:
            decoded = "".join(chr(int(n)) for n in re.split(r"\s*,\s*", m.group(1).strip()))
        except ValueError:
            continue
        if "@" in decoded:
            out.append(decoded.removeprefix("mailto:"))

    for m in _REVERSED_TOKEN.finditer(text or ""):
        token = m.group(0)
        forward = token[::-1]
        local, _, domain = forward.partition("@")
        if not local or "." not in domain:
            continue
        # A reversed address is only believable when the forward form ends in a
        # real TLD AND the token as written does not (it ends in a reversed label).
        if domain.rsplit(".", 1)[-1].lower() in KNOWN_TLDS and token.rsplit("@", 1)[-1].lower() not in KNOWN_TLDS:
            out.append(forward)
    return out


# --- link selection -------------------------------------------------------

_PDF_KEYWORDS = re.compile(
    r"(job|career|recruit|hiring|vacanc|opening|apply|application|polic|privacy|gdpr|"
    r"handbook|onboard|\bjd\b|position|candidate|talent|contact)",
    re.IGNORECASE,
)


def select_pdf_links(parsed_links, limit=6):
    """PDF links worth reading: job descriptions, policies, handbooks."""
    picked, seen = [], set()
    for url, label in parsed_links or []:
        path = urlparse(url).path.lower()
        if not path.endswith(".pdf") or url in seen:
            continue
        if _PDF_KEYWORDS.search(url) or _PDF_KEYWORDS.search(label or ""):
            seen.add(url)
            picked.append({"url": url, "label": (label or "")[:120]})
            if len(picked) >= limit:
                break
    return picked


# --- extended paths -------------------------------------------------------

EXTENDED_PATHS = (
    "/career", "/careers/", "/join", "/join-our-team", "/jobs/", "/openings",
    "/vacancies", "/open-positions", "/current-openings", "/work-with-us",
    "/about/careers", "/company/careers", "/en/careers", "/en/jobs", "/careers/open-positions",
    "/contact/", "/contact-us/", "/support", "/press", "/media", "/legal",
    "/terms", "/gdpr", "/dpo", "/culture", "/life", "/humans.txt",
    # other languages: German, Spanish, French, Portuguese
    "/karriere", "/stellenangebote", "/kontakt", "/impressum",
    "/empleo", "/trabaja-con-nosotros", "/carrieres", "/emploi", "/vagas", "/trabalhe-conosco",
)


def extended_paths(actual_base, seen_urls, limit=14):
    """Extra URLs on the company's own host that the normal crawl does not try."""
    base = actual_base.rstrip("/")
    urls = []
    for path in EXTENDED_PATHS:
        u = f"{base}{path}"
        key = u.rstrip("/")
        if key in seen_urls or u in seen_urls:
            continue
        seen_urls.add(key)
        urls.append(u)
        if len(urls) >= limit:
            break
    return urls


# --- subdomains -----------------------------------------------------------

_SUBDOMAIN_KEYWORD = re.compile(
    r"(^|[.-])(career|careers|job|jobs|hire|hiring|talent|join|joinus|people|team|apply|"
    r"recruit|recruiting|recruitment|work|opportunities|hr|life)([.-]|$)",
    re.IGNORECASE,
)
_GUESS_PREFIXES = (
    "careers", "career", "jobs", "join", "hiring", "talent", "people",
    "recruit", "apply", "work", "hr", "opportunities", "joinus", "life",
)
_NAME_VALUE_RE = re.compile(r'"name_value"\s*:\s*"([^"]*)"')


def _resolves(host):
    """True if `host` resolves. Blocking: call in a thread.

    One A query is enough (it follows CNAMEs); AAAA is tried only when the name
    exists but has no A record. A name that does not exist returns at once.
    """
    if _dns_resolver is None:
        return False
    resolver = _dns_resolver.Resolver()
    resolver.lifetime = 2.0
    resolver.timeout = 2.0
    try:
        resolver.resolve(host, "A")
        return True
    except _dns_resolver.NoAnswer:
        try:
            resolver.resolve(host, "AAAA")
            return True
        except Exception:
            return False
    except Exception:
        return False


def certspotter_url(base_root):
    """CertSpotter: every issued certificate's DNS names for base_root and its subdomains."""
    return (
        f"https://api.certspotter.com/v1/issuances?domain={base_root}"
        "&include_subdomains=true&expand=dns_names"
    )


def ct_url(base_root):
    """crt.sh query for every unexpired certificate hostname under `base_root`."""
    return f"https://crt.sh/?q=%25.{base_root}&output=json&exclude=expired&deduplicate=Y"


async def discover_subdomains(base_root, client, limit=5):
    """Hostnames like careers.acme.com: from CT logs, then DNS guesses.

    Returns base URLs (https://host). Every candidate must end in `base_root`.
    """
    from . import crawler

    found = []  # ordered, deduped

    def _add(host):
        host = host.strip().lower().lstrip("*.").rstrip(".")
        if not host or host == base_root or not host.endswith("." + base_root):
            return
        if host not in found:
            found.append(host)

    # 1. Certificate Transparency: every certificate ever issued for the domain
    #    names its hostnames, including ones that are not linked from anywhere.
    #    CertSpotter answers in seconds; crt.sh is the slow fallback.
    def _keep(name):
        prefix = name.split("." + base_root)[0] if name.endswith(base_root) else ""
        if _SUBDOMAIN_KEYWORD.search(prefix):
            _add(name)

    certspotter_ok = False
    try:
        headers = {"Authorization": f"Bearer {CERTSPOTTER_API_KEY}"} if CERTSPOTTER_API_KEY else None
        text, _, status, _, err = await asyncio.wait_for(
            crawler._safe_fetch(
                certspotter_url(base_root), accept="application/json", client=client, extra_headers=headers
            ),
            timeout=8.0,
        )
        if not err and status == 200 and text:
            import json

            for issuance in json.loads(text):
                for name in issuance.get("dns_names") or []:
                    _keep(name)
            certspotter_ok = True
    except Exception:
        pass

    if not certspotter_ok:
        try:
            text, _, status, _, err = await asyncio.wait_for(
                crawler._safe_fetch(ct_url(base_root), accept="application/json", client=client),
                timeout=9.0,
            )
            if not err and status == 200 and text:
                for blob in _NAME_VALUE_RE.findall(text):
                    for name in blob.split("\\n"):
                        _keep(name)
        except Exception:
            pass

    ct_found = len(found)

    # 2. DNS guesses, discarded when the domain answers for every name (wildcard).
    if ct_found < limit:
        try:
            random_label = "zz" + "".join(random.choices(string.ascii_lowercase, k=10))
            guesses = [f"{p}.{base_root}" for p in _GUESS_PREFIXES]
            probe, *answers = await asyncio.gather(
                asyncio.to_thread(_resolves, f"{random_label}.{base_root}"),
                *(asyncio.to_thread(_resolves, h) for h in guesses),
                return_exceptions=True,
            )
            if probe is not True:
                for host, ok in zip(guesses, answers):
                    if ok is True:
                        _add(host)
        except Exception:
            pass

    return [f"https://{h}" for h in found[:limit]]


# --- JavaScript-rendered pages (Jina Reader) -------------------------------

_MD_LINK_RE = re.compile(r"\[([^\]]{0,200})\]\((https?://[^)\s]+)\)")
_CAREER_LINK_RE = re.compile(
    r"(career|job|join|hiring|recruit|talent|contact|team|people|work-with-us|vacanc|opening)",
    re.IGNORECASE,
)


def jina_url(url):
    return f"https://r.jina.ai/{url}"


async def jina_read(url, client, with_links=False):
    """The page as Jina Reader renders it (JavaScript executed), as markdown. None on failure.

    `with_links` appends Jina's list of every link and button on the page, which
    is how career links hidden inside JS menus get found.
    """
    from . import crawler

    _, unsafe = await asyncio.to_thread(crawler._check_safe_url, url)
    if unsafe or not _JINA_WINDOW.allow():
        return None
    headers = {"X-Return-Format": "markdown", "X-Timeout": "15"}
    if with_links:
        headers["X-With-Links-Summary"] = "true"
    if JINA_API_KEY:
        headers["Authorization"] = f"Bearer {JINA_API_KEY}"
    try:
        text, _, status, _, err = await asyncio.wait_for(
            crawler._safe_fetch(jina_url(url), accept="text/plain,text/markdown,*/*", client=client, extra_headers=headers),
            timeout=20.0,
        )
    except Exception:
        return None
    if err or status != 200 or not text:
        return None
    return text


def markdown_links(markdown):
    return [(u.rstrip(".,;"), label) for label, u in _MD_LINK_RE.findall(markdown or "")]


async def mine_rendered(actual_base, base_root, target_host, client, max_pages=4):
    """Render the homepage and up to three career/contact pages through Jina Reader.

    Catches sites whose careers page or contact address only exists after
    JavaScript runs, without running a browser on this server.
    """
    from . import crawler

    entries, checked, seen = [], [], set()

    async def _absorb(url, markdown):
        # Rendered app pages are full of demo data ("lee@acme.com" in a product
        # screenshot), so only the company's own addresses are kept.
        found = [
            f for f in crawler.extract_emails_from_text(markdown)
            if f["email"].rsplit("@", 1)[1] == base_root or f["email"].rsplit("@", 1)[1].endswith("." + base_root)
        ]
        for f in found:
            f["source_url"] = url
        ranked = await asyncio.to_thread(crawler._enrich_and_rank_emails, found, target_host, url)
        for r in ranked:
            r["source_type"] = "rendered"
        entries.extend(ranked)
        checked.append({"url": url, "title": "Rendered by Jina Reader", "emails_found": len(ranked)})

    home = await jina_read(actual_base, client, with_links=True)
    targets = []
    if home:
        await _absorb(actual_base, home)
        seen.add(actual_base.rstrip("/"))
        for link, label in markdown_links(home):
            clean = link.split("#", 1)[0].rstrip("/")
            host = (urlparse(clean).hostname or "").lower()
            if not (host == base_root or host.endswith("." + base_root)):
                continue
            if clean in seen or not _CAREER_LINK_RE.search(f"{clean} {label}"):
                continue
            if urlparse(clean).path.lower().endswith((".pdf", ".png", ".jpg", ".svg")):
                continue
            seen.add(clean)
            targets.append(clean)
    targets = targets[: max(0, max_pages - 1)]
    pages = await asyncio.gather(*(jina_read(u, client) for u in targets), return_exceptions=True)
    for url, md in zip(targets, pages):
        if isinstance(md, str) and md:
            await _absorb(url, md)
    return entries, checked


# --- Web search (Tavily) ----------------------------------------------------

TAVILY_URL = "https://api.tavily.com/search"


async def _tavily_post(client, payload):
    """POST to Tavily. Separate so tests can replace it. Returns parsed JSON or None."""
    import httpx

    headers = {"Authorization": f"Bearer {TAVILY_API_KEY}", "Content-Type": "application/json"}
    if client is not None:
        resp = await client.post(TAVILY_URL, json=payload, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=15.0) as own:
            resp = await own.post(TAVILY_URL, json=payload, headers=headers)
    if resp.status_code != 200:
        return None
    return resp.json()


# Sites that list guessed "email format" patterns (jane.doe@...) or sell contact
# data. Their addresses are not published by the company, so they are skipped.
_PATTERN_SITE_HOSTS = (
    "rocketreach.co", "leadiq.com", "zoominfo.com", "apollo.io", "hunter.io",
    "signalhire.com", "contactout.com", "lusha.com", "adapt.io", "snov.io",
    "voilanorbert.com", "emailformat.com", "email-format.com", "clearbit.com",
    "seamless.ai", "kaspr.io", "uplead.com", "anymailfinder.com", "findthatlead.com",
    "salesintel.io", "datanyze.com", "aeroleads.com", "getprospect.com", "skrapp.io",
)


def _is_pattern_site(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _PATTERN_SITE_HOSTS)


async def search_mentions(base_root, target_host, client, max_results=8):
    """Pages elsewhere on the web (job boards, posts) that publish an @base_root address.

    Only addresses on the company's own domain are kept, each cited to the page
    it was found on. Needs TAVILY_API_KEY; uses 1 credit (basic search).
    """
    from . import crawler

    if not TAVILY_API_KEY or not _TAVILY_WINDOW.allow():
        return [], []
    query = (
        f'"@{base_root}" (careers OR jobs OR hiring OR recruitment OR '
        '"send your resume" OR "send your CV" OR "apply")'
    )
    payload = {
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
        "include_raw_content": "text",
    }
    try:
        data = await asyncio.wait_for(_tavily_post(client, payload), timeout=15.0)
    except Exception:
        return [], []
    if not isinstance(data, dict):
        return [], []

    entries, checked = [], []
    for result in data.get("results") or []:
        url = result.get("url") or ""
        if _is_pattern_site(url):
            continue
        text = f"{result.get('content') or ''}\n{(result.get('raw_content') or '')[:100_000]}"
        found = [
            f for f in crawler.extract_emails_from_text(text)
            if f["email"].rsplit("@", 1)[1] == base_root or f["email"].rsplit("@", 1)[1].endswith("." + base_root)
        ]
        if not found:
            continue
        for f in found:
            f["source_url"] = url
        ranked = await asyncio.to_thread(crawler._enrich_and_rank_emails, found, target_host, url)
        for r in ranked:
            r["source_type"] = "web_search"
        entries.extend(ranked)
        checked.append({"url": url, "title": (result.get("title") or "Web search result")[:120], "emails_found": len(ranked)})
    return entries, checked


# --- sitemaps -------------------------------------------------------------

_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.IGNORECASE)
_SITEMAP_KEYWORD = re.compile(
    r"(career|job|hiring|join|recruit|talent|contact|about|team|people|leader|founder|"
    r"work-with-us|privacy|imprint|vacanc|opening|apply|karriere|kontakt|impressum|"
    r"empleo|emploi|vagas|legal|gdpr)",
    re.IGNORECASE,
)
_DEFAULT_SITEMAPS = (
    "/sitemap.xml", "/sitemap_index.xml", "/sitemap.xml.gz", "/wp-sitemap.xml",
    "/page-sitemap.xml", "/sitemap-pages.xml",
)


def _sitemap_text(raw, url):
    """Decode a sitemap body, un-gzipping when it is gzip (with a size cap)."""
    if raw[:2] == b"\x1f\x8b" or url.lower().endswith(".gz"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                raw = gz.read(_MAX_GZ_BYTES)
        except Exception:
            return ""
    return raw.decode("utf-8", errors="replace")


async def deep_sitemap_urls(base_url, base_root, seen_urls, client, limit=10, max_sitemaps=8):
    """Career/contact-looking URLs from robots.txt sitemaps, plain and gzipped, nested."""
    from . import crawler

    queue = []
    robots, _, status, _, err = await crawler._safe_fetch(
        f"{base_url}/robots.txt", accept="text/plain,*/*", client=client
    )
    if not err and status == 200 and robots:
        for line in robots.splitlines():
            if line.lower().startswith("sitemap:"):
                sm = line.split(":", 1)[1].strip()
                if sm.startswith(("http://", "https://")) and sm not in queue:
                    queue.append(sm)
    for path in _DEFAULT_SITEMAPS:
        if f"{base_url}{path}" not in queue:
            queue.append(f"{base_url}{path}")

    def _in_scope(u):
        host = (urlparse(u).hostname or "").lower()
        return host == base_root or host.endswith("." + base_root)

    urls, visited = [], set()
    while queue and len(visited) < max_sitemaps and len(urls) < limit:
        sm_url = queue.pop(0)
        if sm_url in visited or not _in_scope(sm_url):
            continue
        visited.add(sm_url)
        raw, _, status, _, err = await crawler._safe_fetch_raw(
            sm_url, accept="application/xml,text/xml,application/gzip,*/*", client=client,
            max_bytes=_MAX_GZ_BYTES,
        )
        if err or status != 200 or not raw:
            continue
        text = _sitemap_text(raw, sm_url)
        if "<sitemapindex" in text.lower():
            for loc in _LOC_RE.findall(text):
                if _in_scope(loc.strip()):
                    queue.append(loc.strip())
            continue
        for loc in _LOC_RE.findall(text):
            u = loc.strip().rstrip("/")
            if not _in_scope(u) or u in seen_urls or not _SITEMAP_KEYWORD.search(u):
                continue
            seen_urls.add(u)
            urls.append(u)
            if len(urls) >= limit:
                break
    return urls


# --- PDFs -----------------------------------------------------------------

def _read_pdf(data):
    """(text, mailto_addresses) from PDF bytes. Blocking: call in a thread."""
    if PdfReader is None:
        return "", []
    reader = PdfReader(io.BytesIO(data))
    if getattr(reader, "is_encrypted", False):
        try:
            reader.decrypt("")
        except Exception:
            return "", []
    texts, mailtos = [], []
    for page in list(reader.pages)[:_MAX_PDF_PAGES]:
        try:
            texts.append(page.extract_text() or "")
        except Exception:
            pass
        try:
            for annot in page.get("/Annots") or []:
                action = annot.get_object().get("/A")
                uri = action.get("/URI") if action else None
                if isinstance(uri, str) and uri.lower().startswith("mailto:"):
                    mailtos.append(uri[7:].split("?", 1)[0])
        except Exception:
            pass
    return "\n".join(texts)[:200_000], mailtos


async def mine_pdfs(pdf_links, base_root, target_host, client, limit=3):
    """Read same-company PDFs (job descriptions, policies) for published addresses.

    Returns (entries, checked) where `checked` is a list of {url, title, emails_found}.
    """
    from . import crawler

    if PdfReader is None:
        return [], []

    entries, checked = [], []
    for link in pdf_links[:limit]:
        url = link["url"]
        host = (urlparse(url).hostname or "").lower()
        if not (host == base_root or host.endswith("." + base_root)):
            continue
        raw, final_url, status, headers, err = await crawler._safe_fetch_raw(
            url, accept="application/pdf,*/*", client=client, max_bytes=_MAX_PDF_BYTES
        )
        if err or status != 200 or not raw or not raw.startswith(b"%PDF"):
            continue
        try:
            text, mailtos = await asyncio.to_thread(_read_pdf, raw)
        except Exception:
            continue
        found = crawler.extract_emails_from_text(text, mailto_list=mailtos)
        for f in found:
            f["source_url"] = final_url
            f["source_type"] = "pdf"
        ranked = await asyncio.to_thread(crawler._enrich_and_rank_emails, found, target_host, final_url)
        for r in ranked:
            r["source_type"] = "pdf"
        entries.extend(ranked)
        checked.append({"url": final_url, "title": link.get("label") or "PDF document", "emails_found": len(ranked)})
    return entries, checked


# --- Internet Archive -----------------------------------------------------

_WAYBACK_PATHS = ("/careers", "/career", "/jobs", "/join-us", "/contact", "/contact-us", "/about", "/team")
_WAYBACK_PRIORITY = re.compile(r"(career|job|hiring|join|vacanc)", re.IGNORECASE)
_WAYBACK_OLD = "20220101"
_WAYBACK_URL_RE = re.compile(r"/web/\d+/(https?://.+)$")


def wayback_api_url(host, path, timestamp=None):
    """Availability API URL: the capture of host/path closest to `timestamp` (default: newest)."""
    url = f"https://archive.org/wayback/available?url={host}{path}"
    return f"{url}&timestamp={timestamp}" if timestamp else url


async def _closest_snapshot(host, path, timestamp, client, sem):
    """(timestamp, original_url) of an archived 200 capture, or None."""
    from . import crawler
    import json

    async with sem:
        try:
            text, _, status, _, err = await asyncio.wait_for(
                crawler._safe_fetch(wayback_api_url(host, path, timestamp), accept="application/json", client=client),
                timeout=10.0,
            )
        except Exception:
            return None
    if err or status != 200 or not text:
        return None
    try:
        closest = (json.loads(text).get("archived_snapshots") or {}).get("closest") or {}
    except ValueError:
        return None
    if not closest.get("available") or str(closest.get("status")) != "200":
        return None
    ts = str(closest.get("timestamp") or "")
    match = _WAYBACK_URL_RE.search(closest.get("url") or "")
    if not ts or not match:
        return None
    return ts, match.group(1)


async def mine_wayback(host, base_root, target_host, client, limit=4):
    """Addresses on archived copies of career/contact pages.

    Asks the Internet Archive for its newest and a 2022 capture of each likely
    page (a few seconds, all at once), then reads the best few. The page may
    have lost the address since, so entries are flagged `archived` with the
    snapshot date, and only addresses on the company's own domain are kept (a
    third-party widget's address is never returned).
    """
    from . import crawler

    sem = asyncio.Semaphore(6)
    probes = [(p, None) for p in _WAYBACK_PATHS] + [(p, _WAYBACK_OLD) for p in _WAYBACK_PATHS]
    found = await asyncio.gather(
        *(_closest_snapshot(host, p, t, client, sem) for p, t in probes), return_exceptions=True
    )

    snapshots, seen = [], set()
    for snap in found:
        if isinstance(snap, tuple) and snap not in seen:
            seen.add(snap)
            snapshots.append(snap)
    # career-ish pages first, then older captures (more likely to differ from the live page)
    snapshots.sort(key=lambda s: (0 if _WAYBACK_PRIORITY.search(urlparse(s[1]).path) else 1, s[0]))

    entries, checked = [], []
    for ts, original in snapshots[:limit]:
        snap_url = f"https://web.archive.org/web/{ts}id_/{original}"
        body, _, status, _, err = await crawler._safe_fetch(snap_url, client=client)
        if err or status != 200 or not body:
            continue
        _, _, clean_text, script_text, _, mailtos, _ = crawler._parse_html_document(body, original)
        raw = crawler.extract_emails_from_text(
            f"{clean_text}\n{script_text}" if script_text else clean_text, mailto_list=mailtos
        )
        raw = [f for f in raw if f["email"].rsplit("@", 1)[1].endswith(base_root)]
        for f in raw:
            f["source_url"] = snap_url
        ranked = await asyncio.to_thread(crawler._enrich_and_rank_emails, raw, target_host, snap_url)
        for r in ranked:
            r["archived"] = True
            r["archived_at"] = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) >= 8 else ts
            r["source_type"] = "wayback"
        entries.extend(ranked)
        checked.append({"url": snap_url, "title": "Archived copy", "emails_found": len(ranked)})
    return entries, checked
