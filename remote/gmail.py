"""Sending mail with the caller's Google access token.

The OAuth proxy hands us a live access token per request, so nothing is stored
and nothing is refreshed here.
"""
import base64
import secrets
from email.message import EmailMessage

import httpx
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"


def generate_message_id(sender=None):
    """Generate an RFC 5322 Message-ID so replies can reference this email."""
    domain = "setu.mimanasa.online"
    if sender and "@" in sender:
        candidate = sender.rsplit("@", 1)[1].strip().strip(">")
        if candidate:
            domain = candidate
    return f"<setu.{secrets.token_hex(12)}@{domain}>"


def service_for(access_token):
    return build(
        "gmail",
        "v1",
        credentials=Credentials(token=access_token),
        cache_discovery=False,
    )


async def fetch_identity(access_token):
    """The signed-in user's sub/email/name.

    gmail.send alone cannot call users.getProfile, so identity comes from the
    OpenID userinfo endpoint (covered by the openid + userinfo.email scopes).
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(
            USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}
        )
        response.raise_for_status()
        data = response.json()

    return {
        "sub": data.get("sub"),
        "email": data.get("email"),
        "name": data.get("name"),
    }


async def revoke_token(access_token):
    """Revoke the Google grant behind this token. Best effort: True if Google accepted it.

    Revoking an access token ends the user's whole grant to Setu, so any stored
    refresh token stops working too.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(REVOKE_URL, data={"token": access_token})
        return response.status_code == 200
    except Exception:
        return False


def build_message(
    to,
    subject,
    body,
    sender,
    cc=None,
    attachment_bytes=None,
    attachment_filename=None,
    thread_id=None,
    message_id=None,
    in_reply_to=None,
    references=None,
):
    message = EmailMessage()
    message["To"] = to
    message["Subject"] = subject
    if sender:
        message["From"] = sender
    if cc:
        message["Cc"] = cc
    if message_id:
        message["Message-ID"] = message_id
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = references or in_reply_to
    elif references:
        message["References"] = references

    if sender == "himanshuyada70@gmail.com":
        text_footer = "\n\n--\n🚀 Sent via Setu — an MCP-based Gmail automation platform built by Himanshu Yadav (himanshuyada70@gmail.com)\n🔗 https://setu.mimanasa.online"
        html_body = body.replace("\n", "<br>")
        html_footer = """
<br><br>
<div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; font-size: 13px; color: #555; border-top: 1px solid #eee; padding-top: 15px; margin-top: 20px;">
  <table cellpadding="0" cellspacing="0" border="0" style="width: 100%;">
    <tr>
      <td style="width: 30px; vertical-align: top;">
        <a href="https://setu.mimanasa.online"><img src="https://setu.mimanasa.online/_next/image?url=%2Flogo.png&amp;w=64&amp;q=75" alt="Setu" width="20" height="20" style="display: block; border-radius: 4px; background-color: #f0f0f0; border: none;"></a>
      </td>
      <td style="vertical-align: top; line-height: 1.4;">
        <span style="font-weight: 600; color: #333;"><a href="https://setu.mimanasa.online" style="color: #2563eb; text-decoration: none;">Setu</a></span><br>
        Sent via Setu — an MCP-based Gmail automation platform built by <strong>Himanshu Yadav</strong> (<a href="mailto:himanshuyada70@gmail.com" style="color: #666; text-decoration: none;">himanshuyada70@gmail.com</a>)
      </td>
    </tr>
  </table>
</div>
"""
        message.set_content(body + text_footer)
        message.add_alternative(html_body + html_footer, subtype='html')
    else:
        message.set_content(body)

    if attachment_bytes:
        filename = attachment_filename or "Resume.pdf"
        message.add_attachment(
            attachment_bytes,
            maintype="application",
            subtype="pdf",
            filename=filename,
        )

    payload = {"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()}
    if thread_id:
        payload["threadId"] = thread_id
    return payload


def send(
    access_token,
    to,
    subject,
    body,
    sender=None,
    cc=None,
    attachment_bytes=None,
    attachment_filename=None,
    thread_id=None,
    in_reply_to=None,
    references=None,
):
    """Send one email. Failures come back as data so one bad row in a batch
    does not abort the rest."""
    rfc_message_id = generate_message_id(sender)
    try:
        payload = build_message(
            to,
            subject,
            body,
            sender,
            cc,
            attachment_bytes=attachment_bytes,
            attachment_filename=attachment_filename,
            thread_id=thread_id,
            message_id=rfc_message_id,
            in_reply_to=in_reply_to,
            references=references,
        )
        sent = (
            service_for(access_token)
            .users()
            .messages()
            .send(userId="me", body=payload)
            .execute()
        )
        return {
            "success": True,
            "to": to,
            "subject": subject,
            "message_id": sent["id"],
            "thread_id": sent.get("threadId") or thread_id,
            "rfc_message_id": rfc_message_id,
            "in_reply_to": in_reply_to,
        }
    except Exception as exc:
        return {
            "success": False,
            "to": to,
            "subject": subject,
            "error": str(exc),
            "thread_id": thread_id,
            "rfc_message_id": rfc_message_id,
            "in_reply_to": in_reply_to,
        }
