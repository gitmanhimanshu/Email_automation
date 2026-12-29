"""PDF attachment resolver and downloader for email applications.

Fetches PDF files from Google Drive URLs or direct web links (and, in the local
stdio server only, from a file path on the user's own computer), and packages
them for MIME attachment without requiring extra Google Drive API scopes.
"""
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from . import config

_DRIVE_ID_RE = re.compile(r"/d/([a-zA-Z0-9_-]+)")


def extract_drive_id(url: str) -> str | None:
    """Extracts the Google Drive / Docs file ID from a URL."""
    if not url:
        return None
    match = _DRIVE_ID_RE.search(url)
    if match:
        return match.group(1)

    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        return qs["id"][0]
    return None


def format_pdf_filename(user_name: str | None = None) -> str:
    """Generate a clean, recruiter-friendly filename e.g. Resume_Himanshu_Yadav.pdf."""
    if not user_name:
        return "Resume.pdf"
    clean = re.sub(r"[^\w\s-]", "", user_name).strip()
    clean = re.sub(r"[-\s]+", "_", clean)
    return f"Resume_{clean}.pdf" if clean else "Resume.pdf"


_OWN_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _own_file_url(url: str) -> bool:
    """True for a file this server stores and serves itself: BASE_URL/f/<id>.

    Only a plain id may follow /f/ (no further slash, dot, query or fragment),
    so the URL cannot be walked to another path on this server.
    """
    prefix = config.BASE_URL + "/f/"
    return url.startswith(prefix) and _OWN_FILE_ID.fullmatch(url[len(prefix):]) is not None


async def fetch_public(
    url: str, headers: dict | None = None, max_bytes: int | None = None
) -> tuple[bytes | None, int, str, str, str | None]:
    """GET a link a user gave us. Returns (body, status, content_type, final_url, error).

    The caller of the hosted server is a remote user, so the URL is untrusted.
    A user's own upload (BASE_URL/f/<id>) is fetched directly, without following
    redirects. Every other URL goes through the crawler's guarded fetch, which
    refuses loopback, private and link-local addresses on every redirect hop,
    so a link can never be used to read this server's internal network.
    """
    limit = max_bytes or config.MAX_FILE_BYTES + 1
    if _own_file_url(url):
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=False, headers=headers) as client:
                res = await client.get(url)
        except httpx.HTTPError as exc:
            return None, 0, "", url, f"Request failed: {exc}"
        return res.content[:limit], res.status_code, res.headers.get("content-type", "").lower(), str(res.url), None

    from . import crawler  # imported late: crawler imports verify, which imports this module

    raw, final_url, status, hdrs, err = await crawler._safe_fetch_raw(
        url, accept="application/pdf,*/*;q=0.8", max_bytes=limit, extra_headers=headers
    )
    if err or raw is None:
        return None, 0, "", final_url or url, err or "Request failed."
    content_type = next((str(v) for k, v in hdrs.items() if str(k).lower() == "content-type"), "").lower()
    return raw, status, content_type, final_url, None


async def fetch_pdf(url_or_path: str, user_name: str | None = None) -> tuple[bytes | None, str | None, str | None]:
    """Fetch PDF bytes from a Google Drive link or a public URL.
    Guaranteed never to raise an unhandled exception or crash.

    Used by the hosted server, where the caller is a remote user: a path on
    this server's disk is never read (it would be the server's file, not the
    user's), and the URL is fetched through fetch_public. The local stdio
    server uses fetch_pdf_sync, which still accepts a path on the user's own
    computer.

    Returns: (pdf_bytes, filename, error_message)
    """
    try:
        target = (url_or_path or "").strip()
        if not target:
            return None, None, "No resume link or file path provided."

        filename = format_pdf_filename(user_name)

        # 1. Must be an HTTP(S) URL. A local path is refused here on purpose.
        if not target.startswith(("http://", "https://")):
            return None, None, "Only http(s) links can be attached."

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        }

        # 3. Google Drive / Docs handling
        drive_id = extract_drive_id(target)
        download_urls = []
        if drive_id:
            if "docs.google.com/document" in target:
                download_urls.append(f"https://docs.google.com/document/d/{drive_id}/export?format=pdf")
            download_urls.extend([
                f"https://drive.usercontent.google.com/download?id={drive_id}&export=download&authuser=0",
                f"https://drive.google.com/uc?export=download&id={drive_id}",
            ])
        else:
            # Generic URL (e.g. Dropbox dl=1)
            if "dropbox.com" in target and "?dl=0" in target:
                target = target.replace("?dl=0", "?dl=1")
            download_urls.append(target)

        for d_url in download_urls:
            try:
                content, status, content_type, _final, err = await fetch_public(d_url, headers)
                if err or content is None:
                    continue
                if status == 200 and 100 < len(content) <= config.MAX_FILE_BYTES:
                    # Check for PDF magic bytes (%PDF) or application/pdf header
                    if content.startswith(b"%PDF") or "application/pdf" in content_type or "octet-stream" in content_type:
                        return content, filename, None
                    # Fallback for binary file if not HTML
                    if len(content) > 1000 and b"<!DOCTYPE html" not in content[:200]:
                        return content, filename, None
            except Exception:
                continue

        return None, None, "Could not extract a valid PDF from the link."
    except Exception as exc:
        return None, None, f"PDF extraction safely skipped ({exc})"


def fetch_pdf_sync(url_or_path: str, user_name: str | None = None) -> tuple[bytes | None, str | None, str | None]:
    """Synchronous version of fetch_pdf. Guaranteed never to raise or crash."""
    try:
        target = (url_or_path or "").strip()
        if not target:
            return None, None, "No resume link or file path provided."

        filename = format_pdf_filename(user_name)

        try:
            local_p = Path(target)
            if local_p.is_file():
                content = local_p.read_bytes()
                if len(content) > 0:
                    return content, local_p.name or filename, None
        except Exception:
            pass

        if not target.startswith(("http://", "https://")):
            return None, None, f"Unsupported link or file path: {target}"

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        }

        drive_id = extract_drive_id(target)
        download_urls = []
        if drive_id:
            if "docs.google.com/document" in target:
                download_urls.append(f"https://docs.google.com/document/d/{drive_id}/export?format=pdf")
            download_urls.extend([
                f"https://drive.usercontent.google.com/download?id={drive_id}&export=download&authuser=0",
                f"https://drive.google.com/uc?export=download&id={drive_id}",
            ])
        else:
            if "dropbox.com" in target and "?dl=0" in target:
                target = target.replace("?dl=0", "?dl=1")
            download_urls.append(target)

        with httpx.Client(timeout=15.0, follow_redirects=True, headers=headers) as client:
            for d_url in download_urls:
                try:
                    res = client.get(d_url)
                    if res.status_code == 200 and len(res.content) > 100:
                        content_type = res.headers.get("content-type", "").lower()
                        if res.content.startswith(b"%PDF") or "application/pdf" in content_type or "octet-stream" in content_type:
                            return res.content, filename, None
                        if len(res.content) > 1000 and b"<!DOCTYPE html" not in res.content[:200]:
                            return res.content, filename, None
                except Exception:
                    continue

        return None, None, "Could not extract a valid PDF from the link."
    except Exception as exc:
        return None, None, f"PDF extraction safely skipped ({exc})"
