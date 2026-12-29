"""Built-in free web crawler and Google Sheets importer for Setu.

Uses only httpx (already in remote/requirements.txt) and the Python standard
library so the hosted Docker image stays lightweight with zero extra runtime
dependencies.
"""
import asyncio
import base64
import csv
import html
import ipaddress
import json
import re
import socket
import time
import zlib
from html.parser import HTMLParser
from io import StringIO
from urllib.parse import unquote, urljoin, urlparse

import httpcore
import httpx

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover - fallback to stdlib HTMLParser
    BeautifulSoup = None

try:
    import tldextract
except ImportError:  # pragma: no cover
    tldextract = None

from . import deepcrawl, verify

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
    "founder", "founders", "hello", "hi", "hey", "team", "contact", "info",
    "connect", "office", "inquiry", "inquiries",
)

_ATS_HOSTS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "apply.workable.com": "workable",
    "jobs.smartrecruiters.com": "smartrecruiters",
    "recruitee.com": "recruitee",
    "breezy.hr": "breezy",
    "wellfound.com": "wellfound",
}

def _registrable_domain(host: str) -> tuple[str, str]:
    """Return (registered_root_domain, org_slug) using tldextract when installed."""
    clean = (host or "").strip().lower().removeprefix("www.")
    if not clean:
        return "", ""
    if tldextract is not None:
        try:
            ext = tldextract.extract(clean)
            if ext.domain and ext.suffix:
                return f"{ext.domain}.{ext.suffix}", ext.domain
            if ext.domain:
                return ext.domain, ext.domain
        except Exception:
            pass
    parts = [p for p in clean.split(".") if p]
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "edu") and len(parts[-1]) == 2:
        return ".".join(parts[-3:]), parts[-3]
    if len(parts) >= 2:
        return ".".join(parts[-2:]), parts[-2]
    return clean, clean

_VENDOR_SCRIPT_RE = re.compile(
    r"(googletagmanager|google-analytics|gtag|analytics|segment|sentry|hotjar|"
    r"intercom|hubspot|stripe|facebook|fbevents|clarity|mixpanel|amplitude|"
    r"polyfill|webpack-runtime|framework-[0-9a-f]+|vendors?[-.])",
    re.IGNORECASE,
)

_HIGH_SIGNAL_SCRIPT_RE = re.compile(
    r"(app|main|index|contact|career|job|team|about|footer|page|layout|chunk)",
    re.IGNORECASE,
)

_BASE64_ATOB_RE = re.compile(r"atob\s*\(\s*['\"]([A-Za-z0-9+/=]{8,120})['\"]\s*\)", re.IGNORECASE)
_JS_CONCAT_RE = re.compile(
    r"['\"]([A-Za-z0-9._%+-]{1,40})['\"]\s*\+\s*['\"]@['\"]\s*\+\s*['\"]([A-Za-z0-9.-]{3,80})['\"]"
)

_CRAWL_CACHE: dict[tuple[str, int, bool], tuple[float, dict]] = {}
_CRAWL_CACHE_TTL = 1800.0


def clear_crawl_cache():
    """Clear the per-domain crawl cache (intended for tests)."""
    _CRAWL_CACHE.clear()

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
    "/people",
    "/join-us",
    "/hiring",
    "/work-with-us",
    "/company",
    "/leadership",
    "/privacy",
    "/imprint",
)

_INTERESTING_LINK_RE = re.compile(
    r"(career|job|hiring|join|recruit|talent|contact|about|team|people|leader|founder|work-with-us|privacy|imprint)",
    re.IGNORECASE,
)

_CF_EMAIL_RE = re.compile(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]{4,})")


def _decode_cfemail(hex_str: str) -> str | None:
    """Decode Cloudflare's hex-XOR email obfuscation (data-cfemail / #hex)."""
    try:
        raw = bytes.fromhex((hex_str or "").strip())
        if len(raw) < 2:
            return None
        key = raw[0]
        return "".join(chr(b ^ key) for b in raw[1:])
    except Exception:
        return None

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
    # is_global also rules out the shared range 100.64.0.0/10, which is_private
    # does not cover and where some clouds keep their metadata service.
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
    )


class _PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Opens connections to public addresses only.

    _check_safe_url looks a name up before the request, but the HTTP client looks
    it up again when it connects, and a hostile DNS server can answer differently
    the second time (DNS rebinding). Here the address that is checked is the
    address that is connected to. TLS still verifies the certificate against the
    hostname, because only the TCP connection uses the address.
    """

    def __init__(self):
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError(f"Could not resolve host {host}: {exc}") from exc

        addresses = list(dict.fromkeys(info[4][0] for info in infos))
        for addr in addresses:
            if not _is_public_ip(addr):
                raise httpcore.ConnectError(f"Blocked non-public IP for host {host}: {addr}")

        error = httpcore.ConnectError(f"Could not resolve host {host}.")
        for addr in sorted(addresses, key=lambda a: ":" in a):  # IPv4 first
            try:
                return await self._inner.connect_tcp(
                    addr, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("Blocked unix socket.")

    async def sleep(self, seconds):
        await self._inner.sleep(seconds)


def _guarded_client():
    """An httpx client that can only connect to public addresses.

    httpx has no public option for the network backend, so it is set on the
    connection pool. If a future httpx moves it, this raises instead of quietly
    returning an unguarded client.
    """
    transport = httpx.AsyncHTTPTransport()
    if not isinstance(getattr(transport._pool, "_network_backend", None), httpcore.AsyncNetworkBackend):
        raise RuntimeError("This httpx/httpcore version is not supported by the SSRF guard.")
    transport._pool._network_backend = _PublicOnlyBackend()
    return httpx.AsyncClient(
        transport=transport, timeout=_FETCH_TIMEOUT, follow_redirects=False, trust_env=False
    )


async def _read_capped(resp, max_bytes):
    """The decoded body, never holding more than max_bytes of it.

    httpx would download and unpack everything first, so a small gzip file could
    expand to hundreds of MB. Reading stops as soon as the cap is reached.
    """
    encoding = resp.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        decoder = None
    elif encoding in ("gzip", "x-gzip", "deflate"):
        decoder = zlib.decompressobj(wbits=47)  # detects gzip or zlib
    else:
        raise ValueError(f"unsupported content encoding {encoding!r}")

    body = bytearray()
    async for chunk in resp.aiter_raw():
        room = max_bytes - len(body)
        if decoder is None:
            body += chunk[:room]
        else:
            try:
                body += decoder.decompress(chunk, room)
            except zlib.error:
                if encoding != "deflate" or body:
                    raise
                decoder = zlib.decompressobj(wbits=-15)  # some servers send raw deflate
                body += decoder.decompress(chunk, room)
        if len(body) >= max_bytes:
            break
    return bytes(body)


def _check_safe_url(url):
    """Validate http(s) URL and block localhost / private / metadata IPs (SSRF guard)."""
    text = (url or "").strip()
    if not text:
        return None, "URL is required."

    if not text.startswith(("http://", "https://")):
        return None, f"URL must start with http:// or https:// (got {text!r})."

    try:
        parsed = urlparse(text)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        return None, f"Invalid URL: {exc}"
    if not host:
        return None, "Invalid URL: no hostname."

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
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError as exc:
        return None, f"Invalid URL: {exc}"
    except OSError as exc:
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


async def _safe_fetch_raw(
    url,
    *,
    accept="text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    client=None,
    max_bytes=_MAX_BYTES,
    extra_headers=None,
):
    """Fetch a public URL following redirects safely, checking SSRF on every hop.

    Returns (raw_bytes, final_url, status, headers, error). The body is cut at
    `max_bytes`. Binary-safe, so PDFs and gzipped sitemaps can use it too.
    A `client` passed in must come from _guarded_client().
    """
    current = url
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        **(extra_headers or {}),
        "Accept-Encoding": "gzip, deflate",  # what _read_capped can unpack
    }

    async def _run(http_client):
        nonlocal current
        for _ in range(_MAX_REDIRECTS + 1):
            safe_url, err = await asyncio.to_thread(_check_safe_url, current)
            if err:
                return None, current, 0, {}, err

            try:
                async with http_client.stream("GET", safe_url, headers=headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            break
                        current = urljoin(safe_url, loc)
                        continue
                    raw = await _read_capped(resp, max_bytes)
                    return raw, str(resp.url), resp.status_code, dict(resp.headers), None
            except httpx.InvalidURL as exc:
                return None, safe_url, 0, {}, f"Invalid URL: {exc}"
            except (httpx.HTTPError, zlib.error, ValueError) as exc:
                text = str(exc)
                return None, safe_url, 0, {}, text if text.startswith("Blocked") else f"Request failed: {text}"

        return None, current, 0, {}, "Too many redirects."

    if client is not None:
        return await _run(client)

    async with _guarded_client() as own_client:
        return await _run(own_client)


async def _safe_fetch(
    url,
    *,
    accept="text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    client=None,
    extra_headers=None,
):
    """Like _safe_fetch_raw, but decodes the body to text using the response charset."""
    raw, final_url, status, hdrs, err = await _safe_fetch_raw(
        url, accept=accept, client=client, extra_headers=extra_headers
    )
    if err:
        return None, final_url, status, hdrs, err
    content_type = hdrs.get("content-type", "") if hasattr(hdrs, "get") else ""
    if not isinstance(content_type, str):
        content_type = ""
    charset = "utf-8"
    if "charset=" in content_type.lower():
        charset = content_type.lower().split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
    try:
        text = raw.decode(charset, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    return text, final_url, status, hdrs, None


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
        self._in_json_script = False
        self._in_any_script = False
        self._in_title = False
        self.title_parts = []
        self.meta_description = ""
        self.text_parts = []
        self.script_parts = []
        self.script_srcs = []
        self.mailto_emails = []
        self.links = []
        self._current_href = None
        self._current_link_text = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        # Decode Cloudflare protected emails even inside child spans
        cf_hex = attr_map.get("data-cfemail", "").strip()
        if cf_hex:
            decoded = _decode_cfemail(cf_hex)
            if decoded and "@" in decoded:
                self.mailto_emails.append(decoded)

        # Combine split anti-spam attributes (e.g. data-user="hr" data-domain="acme.com")
        u_part = (attr_map.get("data-user") or attr_map.get("data-name") or "").strip()
        d_part = (attr_map.get("data-domain") or attr_map.get("data-host") or "").strip()
        if u_part and d_part and "." in d_part:
            self.mailto_emails.append(f"{u_part}@{d_part}")

        if tag == "script":
            stype = attr_map.get("type", "").lower()
            sid = attr_map.get("id", "").lower()
            src = attr_map.get("src", "").strip()
            if src and not src.startswith(("data:", "blob:")):
                self.script_srcs.append(urljoin(self.base_url, src))
            if "ld+json" in stype or "json" in stype or sid == "__next_data__":
                self._in_json_script = True
            self._in_any_script = True
            self._skip_depth += 1
            return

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
            else:
                cf_match = _CF_EMAIL_RE.search(href)
                if cf_match:
                    decoded = _decode_cfemail(cf_match.group(1))
                    if decoded and "@" in decoded:
                        self.mailto_emails.append(decoded)
                if href and not href.startswith(("#", "javascript:", "tel:")):
                    self._current_href = urljoin(self.base_url, href)
                    self._current_link_text = []

        for attr_key in ("data-email", "aria-label", "title", "content"):
            val = attr_map.get(attr_key, "")
            if "@" in val:
                self.text_parts.append(f" {val} ")

        if tag in self._BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            if tag == "script":
                self._in_json_script = False
                self._in_any_script = False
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
        if self._in_json_script:
            if "@" in data or "atob(" in data:
                self.script_parts.append(data[:200_000])
            return
        if self._in_any_script:
            if len(data) <= 200_000 and ("@" in data or "atob(" in data or "__next_f" in data):
                self.script_parts.append(data)
            return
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


def _parse_html_document(raw_html: str, base_url: str):
    """Extract title, description, clean text, script text, script_srcs, mailtos, and links.

    Uses BeautifulSoup (+ lxml when available) for resilient real-world HTML parsing,
    and falls back cleanly to stdlib _PageParser if bs4 is absent.
    """
    if BeautifulSoup is None:
        parser = _PageParser(base_url)
        parser.feed(raw_html or "")
        parser.close()
        return (
            parser.title(),
            parser.meta_description,
            parser.cleaned_text(),
            "\n".join(parser.script_parts),
            parser.script_srcs,
            parser.mailto_emails,
            parser.links,
        )

    try:
        soup = BeautifulSoup(raw_html or "", "lxml")
    except Exception:
        soup = BeautifulSoup(raw_html or "", "html.parser")

    title = " ".join((soup.title.get_text(" ", strip=True) if soup.title else "").split())
    description = ""
    for meta in soup.find_all("meta"):
        mname = (meta.get("name") or meta.get("property") or "").lower()
        if mname in ("description", "og:description") and not description:
            description = (meta.get("content") or "").strip()

    mailto_emails = []
    script_parts = []
    script_srcs = []
    links = []
    extra_attr_tokens = []

    for tag in soup.find_all(True):
        cf_hex = (tag.get("data-cfemail") or "").strip()
        if cf_hex:
            dec = _decode_cfemail(cf_hex)
            if dec and "@" in dec:
                mailto_emails.append(dec)

        u_part = (tag.get("data-user") or tag.get("data-name") or "").strip()
        d_part = (tag.get("data-domain") or tag.get("data-host") or "").strip()
        if u_part and d_part and "." in d_part:
            mailto_emails.append(f"{u_part}@{d_part}")

        for attr_key in ("data-email", "aria-label", "title", "content"):
            val = tag.get(attr_key)
            if isinstance(val, str) and "@" in val:
                extra_attr_tokens.append(val)

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            addr = unquote(href[7:].split("?", 1)[0]).strip()
            if addr:
                mailto_emails.append(addr)
        else:
            cf_match = _CF_EMAIL_RE.search(href)
            if cf_match:
                dec = _decode_cfemail(cf_match.group(1))
                if dec and "@" in dec:
                    mailto_emails.append(dec)
            if href and not href.startswith(("#", "javascript:", "tel:")):
                label = " ".join(a.get_text(" ", strip=True).split())
                links.append((urljoin(base_url, href), label))

    for sc in soup.find_all("script"):
        src = (sc.get("src") or "").strip()
        if src and not src.startswith(("data:", "blob:")):
            script_srcs.append(urljoin(base_url, src))
        stype = (sc.get("type") or "").lower()
        sid = (sc.get("id") or "").lower()
        data = sc.string or sc.get_text() or ""
        if data and len(data) <= 200_000:
            if "ld+json" in stype or "json" in stype or sid == "__next_data__" or (
                "@" in data or "atob(" in data or "__next_f" in data
            ):
                script_parts.append(data)

    for invisible in soup(["script", "style", "noscript", "svg", "template"]):
        invisible.decompose()

    visible = soup.get_text("\n")
    lines = [" ".join(ln.split()) for ln in visible.splitlines()]
    clean_text = "\n".join(ln for ln in lines if ln)
    if extra_attr_tokens:
        clean_text = f"{clean_text}\n{' '.join(extra_attr_tokens)}".strip()

    return (
        title,
        description,
        clean_text,
        "\n".join(script_parts),
        script_srcs,
        mailto_emails,
        links,
    )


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
    if re.fullmatch(r"[0-9a-f]{16,}", local):  # tracking/error-reporting keys (Sentry DSNs etc.), not mailboxes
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

    for match in _JS_CONCAT_RE.finditer(decoded_text):
        cleaned = _clean_email(f"{match.group(1)}@{match.group(2)}")
        if cleaned and cleaned not in found:
            found[cleaned] = {"email": cleaned, "from_mailto": False}

    for match in _BASE64_ATOB_RE.finditer(decoded_text):
        try:
            decoded_b64 = base64.b64decode(match.group(1), validate=True).decode("utf-8", errors="ignore")
        except Exception:
            continue
        cleaned = _clean_email(decoded_b64.removeprefix("mailto:"))
        if cleaned and cleaned not in found:
            found[cleaned] = {"email": cleaned, "from_mailto": False}

    # Harder obfuscations: "{at}", full-width @, \\u0040, "name at host dot com",
    # String.fromCharCode(...) and backwards text.
    normalized = deepcrawl.normalize_obfuscation(decoded_text)
    if normalized != decoded_text:
        for match in _EMAIL_RE.finditer(normalized):
            cleaned = _clean_email(match.group(1))
            if cleaned and cleaned not in found:
                found[cleaned] = {"email": cleaned, "from_mailto": False}
    for hidden in deepcrawl.decode_hidden_emails(decoded_text):
        cleaned = _clean_email(hidden)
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
        elif (
            not parsed.path.lower().endswith(_IGNORED_EXTENSIONS)  # PDFs go through deepcrawl.mine_pdfs
            and _INTERESTING_LINK_RE.search(clean_href + " " + label)
            and clean_href not in seen_career
        ):
            seen_career.add(clean_href)
            career_links.append({"url": clean_href, "label": label})

    return ats[:15], career_links[:20]


async def _try_ats_jobs(url, client=None):
    """Fetch structured open roles & published contact emails from Greenhouse, Lever, or Ashby."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]

    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io") and parts:
        board = parts[0]
        api_url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                data = json.loads(text)
                raw_jobs = data.get("jobs") or []
                jobs = [
                    {
                        "title": j.get("title"),
                        "location": (j.get("location") or {}).get("name"),
                        "url": j.get("absolute_url"),
                        "updated_at": j.get("updated_at"),
                    }
                    for j in raw_jobs[:40]
                ]
                blob = "\n".join((j.get("content") or "") for j in raw_jobs[:25])
                ats_emails = extract_emails_from_text(blob)
                return {"provider": "greenhouse", "board": board, "jobs": jobs, "emails": ats_emails}
            except Exception:
                pass

    if host == "jobs.lever.co" and parts:
        company = parts[0]
        api_url = f"https://api.lever.co/v0/postings/{company}?mode=json"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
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
                    blob = "\n".join(
                        (j.get("descriptionPlain") or j.get("description") or "")
                        for j in data[:25]
                    )
                    ats_emails = extract_emails_from_text(blob)
                    return {"provider": "lever", "board": company, "jobs": jobs, "emails": ats_emails}
            except Exception:
                pass

    if host == "jobs.ashbyhq.com" and parts:
        board = parts[0]
        api_url = f"https://api.ashbyhq.com/posting-api/job-board/{board}"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                data = json.loads(text)
                raw_jobs = data.get("jobs") or []
                jobs = [
                    {
                        "title": j.get("title"),
                        "location": j.get("location"),
                        "team": j.get("department") or j.get("team"),
                        "url": j.get("jobUrl") or j.get("applyUrl"),
                    }
                    for j in raw_jobs[:40]
                ]
                blob = "\n".join((j.get("descriptionPlain") or j.get("descriptionHtml") or "") for j in raw_jobs[:25])
                ats_emails = extract_emails_from_text(blob)
                return {"provider": "ashby", "board": board, "jobs": jobs, "emails": ats_emails}
            except Exception:
                pass

    if host == "apply.workable.com" and parts:
        slug = parts[0]
        api_url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                data = json.loads(text)
                raw_jobs = data.get("jobs") or []
                jobs = [
                    {
                        "title": j.get("title"),
                        "location": (j.get("city") or "") or j.get("country"),
                        "team": j.get("department"),
                        "url": j.get("url") or j.get("shortlink"),
                    }
                    for j in raw_jobs[:40]
                ]
                blob = "\n".join((j.get("description") or "") for j in raw_jobs[:25])
                ats_emails = extract_emails_from_text(blob)
                return {"provider": "workable", "board": slug, "jobs": jobs, "emails": ats_emails}
            except Exception:
                pass

    if host == "jobs.smartrecruiters.com" and parts:
        company = parts[0]
        api_url = f"https://api.smartrecruiters.com/v1/companies/{company}/postings?limit=40"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                data = json.loads(text)
                raw_jobs = data.get("content") or []
                jobs = [
                    {
                        "title": j.get("name"),
                        "location": (j.get("location") or {}).get("city"),
                        "team": (j.get("department") or {}).get("label"),
                        "url": f"https://jobs.smartrecruiters.com/{company}/{j.get('id')}" if j.get("id") else None,
                    }
                    for j in raw_jobs[:40]
                ]
                return {"provider": "smartrecruiters", "board": company, "jobs": jobs, "emails": []}
            except Exception:
                pass

    if host.endswith(".recruitee.com"):
        slug = host.split(".", 1)[0]
        api_url = f"https://{slug}.recruitee.com/api/offers/"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                data = json.loads(text)
                raw_jobs = data.get("offers") or []
                jobs = [
                    {
                        "title": j.get("title"),
                        "location": j.get("location"),
                        "team": j.get("department"),
                        "url": j.get("careers_url"),
                    }
                    for j in raw_jobs[:40]
                ]
                blob = "\n".join((j.get("description") or "") for j in raw_jobs[:25])
                ats_emails = extract_emails_from_text(blob)
                return {"provider": "recruitee", "board": slug, "jobs": jobs, "emails": ats_emails}
            except Exception:
                pass

    if host.endswith(".breezy.hr"):
        slug = host.split(".", 1)[0]
        api_url = f"https://{slug}.breezy.hr/json"
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and text:
            try:
                raw_jobs = json.loads(text)
                if isinstance(raw_jobs, list):
                    jobs = [
                        {
                            "title": j.get("name"),
                            "location": (j.get("location") or {}).get("name"),
                            "team": (j.get("department") or ""),
                            "url": j.get("url"),
                        }
                        for j in raw_jobs[:40]
                    ]
                    return {"provider": "breezy", "board": slug, "jobs": jobs, "emails": []}
            except Exception:
                pass

    return None


async def _probe_ats_for_slug(slug: str, client):
    """Concurrently probe Greenhouse, Lever, and Ashby public boards by company slug."""
    clean_slug = re.sub(r"[^a-z0-9-]", "", (slug or "").lower())
    if len(clean_slug) < 2:
        return [], []
    candidates = [
        ("greenhouse", f"https://boards.greenhouse.io/{clean_slug}"),
        ("lever", f"https://jobs.lever.co/{clean_slug}"),
        ("ashby", f"https://jobs.ashbyhq.com/{clean_slug}"),
    ]
    results = await asyncio.gather(
        *(_try_ats_jobs(url, client=client) for _, url in candidates),
        return_exceptions=True,
    )
    found_ats, found_emails = [], []
    for (provider, url), res in zip(candidates, results):
        if isinstance(res, dict) and res.get("jobs"):
            found_ats.append({"provider": provider, "url": url, "label": f"{provider} ({len(res['jobs'])} jobs)"})
            for ae in res.get("emails") or []:
                ae_copy = dict(ae)
                ae_copy["source_url"] = url
                found_emails.append(ae_copy)
    return found_ats, found_emails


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
        (
            title,
            description,
            clean_text,
            script_text,
            script_srcs,
            mailto_list,
            parsed_links,
        ) = _parse_html_document(body or "", final_url)
        ats_links, career_links = _extract_ats_links(parsed_links)
        pdf_links = deepcrawl.select_pdf_links(parsed_links)
    else:
        title = ""
        description = ""
        clean_text = body or ""
        script_text = ""
        script_srcs = []
        mailto_list = []
        ats_links, career_links = [], []
        pdf_links = []

    raw_emails = extract_emails_from_text(
        f"{clean_text}\n{script_text}" if script_text else clean_text,
        mailto_list=mailto_list,
    )
    if ats_data and ats_data.get("emails"):
        seen_raw = {e["email"] for e in raw_emails}
        for ae in ats_data["emails"]:
            if ae["email"] not in seen_raw:
                seen_raw.add(ae["email"])
                raw_emails.append(ae)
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
        "pdf_links": pdf_links,
        "script_srcs": script_srcs[:12],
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


async def _fetch_github_org_contacts(slug: str, client=None):
    """Fetch public company email & homepage from GitHub's zero-key Orgs API."""
    clean_slug = re.sub(r"[^a-z0-9-]", "", (slug or "").lower())
    if len(clean_slug) < 2:
        return None, None
    api_url = f"https://api.github.com/orgs/{clean_slug}"
    try:
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
    except Exception:
        return None, None
    if err or status != 200 or not isinstance(text, str) or not text:
        return None, None
    try:
        data = json.loads(text)
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None
    email = _clean_email(data.get("email"))
    blog = (data.get("blog") or "").strip()
    if blog and not blog.startswith(("http://", "https://")):
        blog = f"https://{blog}"
    return email, blog or None


async def resolve_company_domain(company_name: str, client=None) -> str | None:
    """Resolve a company name (e.g. 'Razorpay') to its domain via Clearbit, GitHub Orgs & DuckDuckGo."""
    query = (company_name or "").strip()
    if not query:
        return None
    from urllib.parse import quote_plus

    # 1. Clearbit public company autocomplete
    api_url = f"https://autocomplete.clearbit.com/v1/companies/suggest?query={quote_plus(query)}"
    try:
        text, _, status, _, err = await _safe_fetch(api_url, accept="application/json", client=client)
        if not err and status == 200 and isinstance(text, str) and text:
            items = json.loads(text)
            if isinstance(items, list) and items:
                q_low = re.sub(r"[^a-z0-9]", "", query.lower())
                for item in items:
                    name = re.sub(r"[^a-z0-9]", "", (item.get("name") or "").lower())
                    dom = (item.get("domain") or "").strip().lower()
                    if dom and (name == q_low or q_low in name):
                        return dom
                first_dom = (items[0].get("domain") or "").strip().lower()
                if first_dom:
                    return first_dom
    except Exception:
        pass

    # 2. GitHub Public Org API (great for dev/tech startups)
    slug = re.sub(r"[^a-z0-9-]", "", query.lower().replace(" ", ""))
    if slug:
        _, blog = await _fetch_github_org_contacts(slug, client=client)
        if blog:
            host = (urlparse(blog).hostname or "").lower().removeprefix("www.")
            if host and "." in host and "github.com" not in host:
                return host

    # 3. DuckDuckGo Instant Answer official entity URL fallback
    try:
        ddg_url = f"https://api.duckduckgo.com/?q={quote_plus(query)}&format=json&no_redirect=1"
        text, _, status, _, err = await _safe_fetch(ddg_url, accept="application/json", client=client)
        if not err and status == 200 and isinstance(text, str) and text:
            data = json.loads(text)
            for key in ("AbstractURL",):
                u = (data.get(key) or "").strip()
                if u.startswith(("http://", "https://")):
                    h = (urlparse(u).hostname or "").lower().removeprefix("www.")
                    if h and not any(w in h for w in ("wikipedia.org", "wikidata.org", "duckduckgo.com", "linkedin.com")):
                        return h
            for res in data.get("Results") or []:
                fu = (res.get("FirstURL") or "").strip()
                if fu.startswith(("http://", "https://")):
                    h = (urlparse(fu).hostname or "").lower().removeprefix("www.")
                    if h and not any(w in h for w in ("wikipedia.org", "duckduckgo.com")):
                        return h
    except Exception:
        pass

    return None


async def _mine_js_bundles(script_srcs, base_root, target_host, client, limit=2):
    """Scan high-signal same-origin JS bundles for embedded emails in SPAs (Next.js/React/Vite)."""
    prioritized = []
    seen = set()
    for src in script_srcs or []:
        clean = src.split("#", 1)[0]
        if clean in seen:
            continue
        seen.add(clean)
        s_host = (urlparse(clean).hostname or "").lower()
        if not (s_host == base_root or s_host.endswith("." + base_root)):
            continue
        if _VENDOR_SCRIPT_RE.search(clean):
            continue
        score = 1 if _HIGH_SIGNAL_SCRIPT_RE.search(clean) else 0
        prioritized.append((score, clean))

    prioritized.sort(key=lambda x: -x[0])
    chosen = [u for _, u in prioritized[:limit]]
    if not chosen:
        return []

    raw_found = {}
    for js_url in chosen:
        text, final_u, status, _, err = await _safe_fetch(js_url, accept="application/javascript,*/*", client=client)
        if err or status >= 400 or not text:
            continue
        chunk = text[:450_000]
        for entry in extract_emails_from_text(chunk):
            addr = entry["email"]
            if addr not in raw_found:
                entry["source_url"] = final_u
                raw_found[addr] = entry

    if not raw_found:
        return []
    return await asyncio.to_thread(
        _enrich_and_rank_emails, list(raw_found.values()), target_host, None
    )


async def _sitemap_career_urls(base_url, base_root, seen_urls, client, limit=6):
    """Discover deep career/contact/privacy URLs via robots.txt Sitemap directives or /sitemap.xml."""
    sitemap_candidates = []
    robots_text, _, r_status, _, r_err = await _safe_fetch(
        f"{base_url}/robots.txt",
        accept="text/plain,*/*",
        client=client,
    )
    if not r_err and r_status == 200 and robots_text:
        for line in robots_text.splitlines():
            if line.lower().startswith("sitemap:"):
                sm = line.split(":", 1)[1].strip()
                if sm.startswith(("http://", "https://")) and sm not in sitemap_candidates:
                    sitemap_candidates.append(sm)

    default_sm = f"{base_url}/sitemap.xml"
    if default_sm not in sitemap_candidates:
        sitemap_candidates.append(default_sm)

    urls = []
    nested_sitemaps = []

    async def _parse_sitemap(sm_url, allow_nested=True):
        text, _, status, _, err = await _safe_fetch(
            sm_url,
            accept="application/xml,text/xml,*/*",
            client=client,
        )
        if err or status >= 400 or not text:
            return
        if allow_nested and "<sitemapindex" in text.lower():
            for sm_loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text, re.IGNORECASE):
                sm_u = sm_loc.strip()
                sm_host = (urlparse(sm_u).hostname or "").lower()
                if sm_host == base_root or sm_host.endswith("." + base_root):
                    nested_sitemaps.append(sm_u)
            return
        for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text, re.IGNORECASE):
            u = loc.strip().rstrip("/")
            u_host = (urlparse(u).hostname or "").lower()
            if not (u_host == base_root or u_host.endswith("." + base_root)):
                continue
            if u in seen_urls or not _INTERESTING_LINK_RE.search(u):
                continue
            seen_urls.add(u)
            urls.append(u)
            if len(urls) >= limit:
                return

    for sm_url in sitemap_candidates[:2]:
        if len(urls) >= limit:
            break
        await _parse_sitemap(sm_url, allow_nested=True)

    for nested in nested_sitemaps[:2]:
        if len(urls) >= limit:
            break
        await _parse_sitemap(nested, allow_nested=False)

    return urls


async def find_company_contacts(domain_or_url, max_pages=8, deep=True, on_progress=None, exhaustive=False):
    """Deep-crawl a company's domain (2-hop pages, JS bundles, subdomains, ATS probing, sitemap, cache)."""
    base_url, host, err = _normalize_domain_or_url(domain_or_url)
    resolved_from_name = False
    if err and (domain_or_url or "").strip() and not (domain_or_url or "").strip().startswith(("http://", "https://")):
        resolved_dom = await resolve_company_domain(domain_or_url)
        if resolved_dom:
            base_url, host, err = _normalize_domain_or_url(resolved_dom)
            resolved_from_name = err is None

    if err:
        return {"success": False, "needs": "company_domain", "error": err}

    max_pages = max(1, min(15, max_pages))
    reg_root, slug_guess = _registrable_domain(host)
    base_root = reg_root or host.removeprefix("www.")
    cache_key = (base_root, max_pages, bool(deep), bool(exhaustive))
    now_ts = time.monotonic()
    cached = _CRAWL_CACHE.get(cache_key)
    if cached and cached[0] > now_ts:
        if on_progress:
            await on_progress(max_pages, max_pages, f"Loaded cached contacts for {host}.")
        res_copy = dict(cached[1])
        res_copy["cached"] = True
        return res_copy

    async with _guarded_client() as client:
        if on_progress:
            await on_progress(0, max_pages, f"Checking {host} homepage...")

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
        pdf_links_all = {}  # url -> {url, label}
        exhaustive_log = []
        wave2_candidates = []
        collected_script_srcs = list(home.get("script_srcs") or [])

        actual_base = base_url
        if home.get("final_url"):
            p = urlparse(home["final_url"])
            if p.scheme and p.netloc:
                actual_base = f"{p.scheme}://{p.netloc}".rstrip("/")

        seen_urls = {base_url.rstrip("/"), actual_base.rstrip("/"), (home.get("final_url") or base_url).rstrip("/")}

        def _absorb(page, collect_second_hop=False):
            if not page.get("success"):
                return
            pages_checked.append({"url": page["final_url"], "title": page.get("title"), "emails_found": len(page.get("emails") or [])})
            for src in page.get("script_srcs") or []:
                if src not in collected_script_srcs:
                    collected_script_srcs.append(src)
            for e in page.get("emails") or []:
                addr = e["email"]
                if addr not in all_emails or (e["from_mailto"] and not all_emails[addr]["from_mailto"]):
                    all_emails[addr] = e
            for a in page.get("ats_links") or []:
                ats_links[a["url"]] = a
            for pl in page.get("pdf_links") or []:
                pdf_links_all.setdefault(pl["url"], pl)
            if collect_second_hop:
                for cl in page.get("career_links") or []:
                    u = cl["url"].rstrip("/")
                    u_host = (urlparse(u).hostname or "").lower()
                    if (u_host == base_root or u_host.endswith("." + base_root)) and u not in seen_urls:
                        seen_urls.add(u)
                        wave2_candidates.append(u)

        _absorb(home, collect_second_hop=False)

        candidate_urls = []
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

        remaining_budget = max(0, max_pages - 1)
        wave1_budget = min(len(candidate_urls), remaining_budget if not deep else max(1, (remaining_budget * 2) // 3))
        to_fetch = candidate_urls[:wave1_budget]
        total_steps = max(1, 1 + remaining_budget)
        if on_progress:
            await on_progress(1, total_steps, f"Crawling {len(to_fetch)} career/contact pages on {host}...")

        sem = asyncio.Semaphore(5)
        completed = 1

        async def _fetch_batch(urls, collect_hop=False):
            nonlocal completed
            if not urls:
                return
            async def _limited(target):
                nonlocal completed
                async with sem:
                    res = await scrape_page(target, max_chars=2500, client=client)
                completed += 1
                if on_progress:
                    path = urlparse(target).path or "/"
                    await on_progress(min(completed, total_steps), total_steps, f"Checked {host}{path}")
                return res
            results = await asyncio.gather(*(_limited(u) for u in urls), return_exceptions=True)
            for res in results:
                if isinstance(res, dict):
                    _absorb(res, collect_second_hop=collect_hop)

        await _fetch_batch(to_fetch, collect_hop=deep)
        used_budget = 1 + len(to_fetch)

        # Wave 2 (Deep): linked ATS boards, sub-pages, careers/jobs subdomains, robots/sitemap, SPA JS bundles, direct ATS probe
        if deep and used_budget < max_pages:
            deep_targets = []
            for a_url in list(ats_links.keys())[:2]:
                if a_url not in seen_urls:
                    seen_urls.add(a_url)
                    deep_targets.append(a_url)
            deep_targets.extend(wave2_candidates)

            if not all_emails:
                sitemap_urls = await _sitemap_career_urls(actual_base, base_root, seen_urls, client)
                deep_targets.extend(sitemap_urls)

                for sub_prefix in ("careers", "jobs"):
                    sub_url = f"https://{sub_prefix}.{base_root}"
                    if sub_url not in seen_urls:
                        seen_urls.add(sub_url)
                        deep_targets.append(sub_url)

            for u in candidate_urls[wave1_budget:]:
                if len(deep_targets) >= (max_pages - used_budget):
                    break
                deep_targets.append(u)

            wave2_fetch = deep_targets[: max(0, max_pages - used_budget)]
            if wave2_fetch:
                if on_progress:
                    await on_progress(
                        min(completed, total_steps),
                        total_steps,
                        f"Deep-crawling {len(wave2_fetch)} sub-pages, subdomains & ATS links on {host}...",
                    )
                await _fetch_batch(wave2_fetch, collect_hop=False)

        # Fallback miners when HTML pages yielded zero hiring/contact emails
        has_good_email = any(e.get("category") in ("hiring", "contact") for e in all_emails.values())
        if deep and not has_good_email:
            if collected_script_srcs:
                if on_progress:
                    await on_progress(min(completed, total_steps), total_steps, f"Mining SPA JS bundles on {host}...")
                js_emails = await _mine_js_bundles(collected_script_srcs, base_root, host, client)
                for e in js_emails:
                    all_emails.setdefault(e["email"], e)

            if not ats_links:
                slug = slug_guess or base_root.split(".", 1)[0]
                probed_ats, probed_emails = await _probe_ats_for_slug(slug, client)
                for pa in probed_ats:
                    ats_links.setdefault(pa["url"], pa)
                if probed_emails:
                    ranked_probed = await asyncio.to_thread(
                        _enrich_and_rank_emails, probed_emails, host, None
                    )
                    for e in ranked_probed:
                        all_emails.setdefault(e["email"], e)

            if not any(e.get("category") in ("hiring", "contact") for e in all_emails.values()):
                gh_slug = slug_guess or base_root.split(".", 1)[0]
                gh_email, _ = await _fetch_github_org_contacts(gh_slug, client=client)
                if gh_email:
                    ranked_gh = await asyncio.to_thread(
                        _enrich_and_rank_emails,
                        [{"email": gh_email, "from_mailto": False, "source_url": f"https://github.com/{gh_slug}"}],
                        host,
                        f"https://github.com/{gh_slug}",
                    )
                    for e in ranked_gh:
                        all_emails.setdefault(e["email"], e)

        # Exhaustive mode: slower, wider sources, only if still nothing usable.
        def _good_count():
            return sum(1 for e in all_emails.values() if e.get("category") in ("hiring", "contact"))

        if exhaustive and deep and _good_count() == 0:
            async def _exhaustive_stage():
                async def _step(name, work):
                    if _good_count() > 0:
                        return
                    before = len(all_emails)
                    if on_progress:
                        await on_progress(min(completed, total_steps), total_steps, f"Exhaustive crawl: {name} on {host}...")
                    try:
                        await work()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    exhaustive_log.append({"source": name, "new_emails": len(all_emails) - before})

                async def _paths():
                    urls = deepcrawl.extended_paths(actual_base, seen_urls, limit=14)
                    await _fetch_batch(urls, collect_hop=False)

                async def _subdomains():
                    try:
                        hosts = await ct_task
                    except Exception:
                        hosts = []
                    for h in hosts:
                        seen_urls.add(h.rstrip("/"))
                    mark = len(wave2_candidates)
                    await _fetch_batch(hosts, collect_hop=True)
                    follow = wave2_candidates[mark:][:6]
                    if follow:
                        await _fetch_batch(follow, collect_hop=False)

                async def _rendered():
                    entries, checked = await deepcrawl.mine_rendered(actual_base, base_root, host, client)
                    pages_checked.extend(checked)
                    for e in entries:
                        all_emails.setdefault(e["email"], e)

                async def _websearch():
                    try:
                        entries, checked = await ws_task
                    except Exception:
                        entries, checked = [], []
                    pages_checked.extend(checked)
                    for e in entries:
                        all_emails.setdefault(e["email"], e)

                async def _sitemaps():
                    urls = await deepcrawl.deep_sitemap_urls(actual_base, base_root, seen_urls, client, limit=10)
                    await _fetch_batch(urls, collect_hop=False)

                async def _pdfs():
                    entries, checked = await deepcrawl.mine_pdfs(
                        list(pdf_links_all.values()), base_root, host, client
                    )
                    pages_checked.extend(checked)
                    for e in entries:
                        all_emails.setdefault(e["email"], e)

                async def _wayback():
                    try:
                        entries, checked = await wb_task
                    except Exception:
                        entries, checked = [], []
                    pages_checked.extend(checked)
                    for e in entries:
                        all_emails.setdefault(e["email"], e)

                # crt.sh and the Internet Archive are slow public APIs (often 10s+),
                # so start both now and let them run while the cheap steps go first.
                ct_task = asyncio.ensure_future(deepcrawl.discover_subdomains(base_root, client))
                wb_task = asyncio.ensure_future(deepcrawl.mine_wayback(host, base_root, host, client))
                # Web search only runs when the operator configured a TAVILY_API_KEY.
                ws_task = (
                    asyncio.ensure_future(deepcrawl.search_mentions(base_root, host, client))
                    if deepcrawl.web_search_enabled()
                    else None
                )
                try:
                    await _step("extra career/contact paths", _paths)
                    await _step("subdomains (CT logs + DNS)", _subdomains)
                    await _step("JS-rendered pages (Jina Reader)", _rendered)
                    await _step("deep sitemaps", _sitemaps)
                    await _step("PDF documents", _pdfs)
                    if ws_task is not None:
                        await _step("web search (Tavily)", _websearch)
                    await _step("web archive", _wayback)
                finally:
                    for bg in (ct_task, wb_task, ws_task):
                        if bg is None:
                            continue
                        if not bg.done():
                            bg.cancel()

            try:
                await asyncio.wait_for(_exhaustive_stage(), timeout=deepcrawl.EXHAUSTIVE_TIMEOUT_S)
            except asyncio.TimeoutError:
                exhaustive_log.append({"source": "timeout", "new_emails": 0})

    if not pages_checked and not ats_links and not all_emails:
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

    result = {
        "success": True,
        "domain": host,
        "resolved_from_name": resolved_from_name,
        "pages_checked": pages_checked,
        "emails": ranked,
        "ats_links": list(ats_links.values()),
        "exhaustive": bool(exhaustive),
        "exhaustive_sources": exhaustive_log,
    }
    _CRAWL_CACHE[cache_key] = (time.monotonic() + _CRAWL_CACHE_TTL, result)
    return result


async def crawl_companies_batch(
    domains_or_urls,
    max_pages_per_company=8,
    max_concurrency=4,
    time_budget_s=60.0,
    on_progress=None,
    exhaustive=False,
):
    """Deep-crawl multiple company domains concurrently with a wall-clock budget."""
    targets = []
    seen = set()
    unresolved = []

    for item in domains_or_urls:
        base_url, host, err = _normalize_domain_or_url(item)
        if err and (item or "").strip() and not (item or "").strip().startswith(("http://", "https://")):
            resolved_dom = await resolve_company_domain(item)
            if resolved_dom:
                base_url, host, err = _normalize_domain_or_url(resolved_dom)
        if err or not host:
            unresolved.append({"input": item, "error": err or "Invalid company domain"})
            continue
        root = host.removeprefix("www.")
        if root in seen:
            continue
        seen.add(root)
        targets.append((item, base_url, host))

    sem = asyncio.Semaphore(max(1, max_concurrency))
    started = time.monotonic()
    total = len(targets)
    done = 0
    company_results = []

    async def _crawl_one(orig_input, url, host):
        nonlocal done
        if time.monotonic() - started >= time_budget_s:
            return {"domain": host, "input": orig_input, "success": False, "error": "Time budget reached"}
        async with sem:
            if time.monotonic() - started >= time_budget_s:
                return {"domain": host, "input": orig_input, "success": False, "error": "Time budget reached"}
            res = await find_company_contacts(
                url, max_pages=max_pages_per_company, deep=True, exhaustive=exhaustive
            )
        done += 1
        if on_progress:
            await on_progress(
                done,
                max(1, total),
                f"Crawled {host} ({done}/{total}) — {len(res.get('emails') or [])} email(s)",
            )
        res["input"] = orig_input
        return res

    if targets:
        gathered = await asyncio.gather(
            *(_crawl_one(orig, u, h) for orig, u, h in targets),
            return_exceptions=True,
        )
        for item in gathered:
            if isinstance(item, dict):
                company_results.append(item)

    return company_results, unresolved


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
