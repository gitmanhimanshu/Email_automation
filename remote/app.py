"""The FastMCP application: Google OAuth in front, tool/route modules behind.

This module owns the `mcp` instance and nothing else. Tools live in tools.py,
public HTTP routes in web.py, the admin API in admin.py — they all import
`mcp` from here and register themselves, so the dependency graph stays a tree.
"""
import asyncio
import inspect
import time

from fastmcp import FastMCP
from fastmcp.server.auth.providers.google import GoogleProvider
from mcp.types import Icon

from . import config, oauth_store, storage

storage.init()

# Re-recording the same user on every request would be a database write per
# MCP call; once per user per this many seconds is enough to keep the roster
# current without that cost.
_SEEN_TTL = 900
_seen = {}


class _RecordingGoogleProvider(GoogleProvider):
    """A GoogleProvider that writes the user down as soon as they authenticate.

    Signing in with Google does not, by itself, touch the database — user rows
    were only created when a tool ran or the dashboard was opened. So anyone who
    added the connector and granted access, but whose assistant had not yet
    called a Setu tool, was fully registered and completely invisible to the
    admin panel.

    verify_token runs on every authenticated MCP request, and MCP clients list
    tools immediately after connecting, so hooking it here catches a user at the
    moment they finish signing in.
    """

    async def verify_token(self, token):
        access = await super().verify_token(token)
        if access is None:
            return None

        claims = getattr(access, "claims", None) or {}
        sub, email = claims.get("sub"), claims.get("email")
        if sub and email:
            now = time.monotonic()
            if _seen.get(sub, 0) < now:
                _seen[sub] = now + _SEEN_TTL
                try:
                    await asyncio.to_thread(
                        storage.upsert_user, sub, email, claims.get("name")
                    )
                except Exception:
                    # Never fail authentication because bookkeeping failed.
                    _seen.pop(sub, None)

        return access


def _build_auth():
    kwargs = dict(
        client_id=config.GOOGLE_CLIENT_ID,
        client_secret=config.GOOGLE_CLIENT_SECRET,
        base_url=config.BASE_URL,
        redirect_path=config.REDIRECT_PATH,
        required_scopes=config.SCOPES,
        # Every app shares one Google client ID, so Google cannot tell them apart and
        # may silently reuse an earlier approval. This page names the app and where the
        # sign-in goes, and ties the sign-in to this browser. Never turn it off.
        require_authorization_consent=True,
    )
    try:
        sig = inspect.signature(GoogleProvider.__init__)
        if "jwt_signing_key" in sig.parameters and config.JWT_SIGNING_KEY:
            kwargs["jwt_signing_key"] = config.JWT_SIGNING_KEY
        if "client_storage" in sig.parameters:
            kwargs["client_storage"] = oauth_store.build_oauth_storage()
    except Exception:
        pass
    return _RecordingGoogleProvider(**kwargs)


auth = _build_auth()

# Patch FastMCP double slash bug in expected token audience for CIMD clients (ChatGPT)
if hasattr(auth, "_cimd_manager") and auth._cimd_manager:
    _orig_validate = auth._cimd_manager.validate_private_key_jwt
    async def _patched_validate(assertion, client, token_endpoint, *args, **kwargs):
        if isinstance(token_endpoint, str):
            token_endpoint = token_endpoint.replace("//token", "/token")
        return await _orig_validate(assertion, client, token_endpoint, *args, **kwargs)
    auth._cimd_manager.validate_private_key_jwt = _patched_validate


_mcp_kwargs = {"auth": auth}
try:
    if "stateless_http" in inspect.signature(FastMCP.__init__).parameters:
        _mcp_kwargs["stateless_http"] = config.STATELESS_HTTP
except Exception:
    pass

mcp = FastMCP(
    "Setu",
    # Name, logo and site shown on the consent page, so people see this is Setu.
    website_url="https://setu.mimanasa.online",
    icons=[Icon(src="https://setu.mimanasa.online/icon.png", mimeType="image/png", sizes=["64x64"])],
    **_mcp_kwargs,
    instructions=(
        "Setu sends email from the signed-in user's own Gmail — not only job "
        "applications. Any email the user asks for is in scope: applications, "
        "meeting requests, follow-ups, introductions, greetings, thank-yous. "
        "The role changes what a good email looks like:\n"
        "  - job_seeker: applying for jobs. Resume link required.\n"
        "  - recruiter: reaching out to candidates about a role they're hiring for.\n"
        "  - professional: everything else — clients, partners, colleagues, "
        "meetings, and everyday professional messages.\n\n"
        "Always work in this order:\n"
        "1. get_my_profile — who they are, their role, plan, and quota.\n"
        "2. If no role is set, ask which one fits and call set_role. Ask; do not "
        "infer it. If their role needs a link and none is saved, ask for it and "
        "call save_link. Do this before writing anything — being told 'no resume "
        "saved' after you've drafted ten emails wastes everyone's time. Never "
        "invent a URL.\n"
        "3. If the user gave you the recipient's address, use it as given. "
        "Research only when you have to find addresses yourself — Setu has "
        "built-in free job discovery and deep crawling tools (`search_jobs`, "
        "`find_multiple_company_emails`, `find_company_emails`, `scrape_careers_page`, "
        "`load_recipients_from_sheet`) so you can search 8 public job boards (Remotive, "
        "Arbeitnow, Remote OK, HN Who is Hiring, Jobicy, Himalayas, Working Nomads, "
        "We Work Remotely), auto-resolve company names via Clearbit/GitHub/DuckDuckGo, "
        "deep-crawl multiple company websites (careers, team, contact, subdomains, "
        "Cloudflare-protected & obfuscated emails, JSON-LD, SPA JS bundles, GitHub Orgs, "
        "Greenhouse/Lever/Ashby/Workable/SmartRecruiters/Recruitee/BreezyHR boards, "
        "robots.txt/sitemap.xml), and read public Google Sheets directly without external plugins. "
        "When the user asks to find HR emails across companies or wants outreach candidates, "
        "prefer `find_multiple_company_emails(companies=..., auto_discover_query=..., min_emails=5)` "
        "so Setu automatically loops across companies until at least 5 verified, uncontacted "
        "addresses are collected in one turn — never stop after finding only 1–2 emails. "
        "If a company that matters yields no hiring/contact address, retry it with "
        "`find_company_emails(company_domain=..., exhaustive=True)`: it adds CT-log "
        "subdomains, extra career paths, JS-rendered pages, gz sitemaps, PDFs, job-board "
        "mentions and archived pages. An email "
        "marked `archived: true` came from an old snapshot, so tell the user where it "
        "came from (`source_url`) and prefer live addresses before sending to it. "
        "Never construct an address from a naming pattern: a wrong address bounces, and "
        "bounces damage the user's Gmail reputation.\n"
        "4. verify_hr_emails — optional, but call it when unsure about an address "
        "you found yourself. Skip it for addresses the user gave you.\n"
        "5. Write the email for its actual recipient and purpose. For "
        "applications, ground it in the real job posting; for a meeting request "
        "or greeting, keep it natural — not everything is a pitch. Always pass "
        "`company` when sending to a company or recruiter (infer from the job "
        "post/domain, or ask the user if no company name was given).\n"
        "6. Show a draft to the user first UNLESS they have explicitly asked you to "
        "send it or automate the process. If they say 'send it' or 'automate it', "
        "proceed with sending directly without asking for further approval.\n"
        "7. send_application or send_applications. For casual or general emails "
        "where the saved link does not belong, pass include_link=false.\n"
        "JOB APPLICATION LOOP: when the user asks you to apply to jobs or reach out "
        "to companies, call start_outreach_goal first. Pass `target` only if the user "
        "named a number; otherwise leave it empty and Setu uses the default of 5 - never "
        "settle for fewer on your own. Then loop: search_jobs -> "
        "find_multiple_company_emails -> draft one tailored email per company -> "
        "(approval unless the user said send/automate) -> send_applications. Every send "
        "response carries `outreach_goal`; while its state is 'in_progress', do NOT end "
        "your turn - go find more NEW companies and continue. Stop only when state is "
        "'complete', a hard stop is reported (daily limit), or you have truly run out "
        "of real companies (say so honestly). Then call complete_outreach_goal and "
        "show a summary table.\n"
        "8. For follow-ups, call get_followups_due (or get_link_activity) to see "
        "who is hot/warm/cold, ask the user before sending, and use send_followup "
        "(or reply_to_send_id in send_application/send_applications) so replies "
        "land inside the same Gmail thread.\n"
        "9. AUTOPILOT (optional, off by default): a scheduled job can apply for the user "
        "without asking each time. Use get_autopilot_settings / set_autopilot only when "
        "the user asks for it. Help them write a short pitch in their own words, show "
        "preview_autopilot_email, and call set_autopilot(enabled=true, i_understand=true) "
        "ONLY after they clearly say yes to emails going out without per-email approval. "
        "Never enable it on your own, and never pass i_understand=true unprompted. "
        "Daily target is 5-10; get_autopilot_report shows what it sent.\n\n"
        "If the user's resume is a FILE rather than a link — attached to this "
        "chat, or sitting on their computer — you cannot save it. You only ever "
        "receive a PDF's extracted text, never the file itself, so anything you "
        "rebuilt from it would be a different document with broken formatting "
        "going out under their name. Never attempt that. Send them to the "
        "dashboard URL in get_my_profile, where they can sign in and upload the "
        "real file, then continue once it is saved.\n\n"
        "Sending is irreversible, but if the user has instructed you to send, do it. "
        "The Free tier allows up to 10 emails per day and the Pro tier allows up to 100 emails per day "
        "(resetting daily at UTC midnight). If a tool reports the daily limit is reached, "
        "inform the user of their plan's daily cap (Free users can upgrade to Pro for 100/day, or wait until tomorrow)."
    ),
)
