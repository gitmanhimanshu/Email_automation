"""Exhaustive-mode sources for the HR email crawler.

The normal crawl (crawler.find_company_contacts) covers a company's homepage,
its obvious careers/contact pages, SPA bundles, ATS boards and GitHub. When that
still finds no hiring or contact address, `exhaustive=True` runs the slower,
wider sources defined here:

    discover_subdomains   Certificate Transparency logs (crt.sh) + verified DNS
                          guesses for careers./jobs./join./talent. hosts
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

This module imports `crawler` lazily because crawler imports this module.
"""
import asyncio
import gzip
import io
import random
import re
import string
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
    try:
        text, _, status, _, err = await asyncio.wait_for(
            crawler._safe_fetch(ct_url(base_root), accept="application/json", client=client),
            timeout=9.0,
        )
        if not err and status == 200 and text:
            for blob in _NAME_VALUE_RE.findall(text):
                for name in blob.split("\\n"):
                    if _SUBDOMAIN_KEYWORD.search(name.split("." + base_root)[0] if name.endswith(base_root) else ""):
                        _add(name)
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
