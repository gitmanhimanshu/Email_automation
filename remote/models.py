"""Input models for the MCP tools. The Field descriptions are read by the
model calling the tool, so they carry instructions, not just types."""
from pydantic import BaseModel, Field


class Candidate(BaseModel):
    email: str = Field(description="The HR or careers address")
    company: str | None = Field(default=None, description="Company it belongs to")
    source_url: str | None = Field(
        default=None,
        description=(
            "The exact page URL where you saw this address. Required. If you did "
            "not see it on a page, do not submit it."
        ),
    )


class Application(BaseModel):
    to: str = Field(description="Recipient address")
    subject: str = Field(description="Subject line")
    body: str = Field(description="Plain text body, written for this company specifically")
    company: str | None = Field(
        default=None,
        description=(
            "Company name (always provide this so open tracking and follow-ups "
            "group by company; infer from the job post/domain or ask the user "
            "if no company name was given)"
        ),
    )
    source_url: str | None = Field(
        default=None, description="Page URL where the address was found"
    )
    link_name: str | None = Field(
        default=None, description="Optional named link to attach for this email"
    )
    attach_pdf: bool | None = Field(
        default=None, description="Whether to attach the resume as a PDF file"
    )
    resume_format: str | None = Field(
        default=None, description="'both' | 'link_only' | 'pdf_only'"
    )
    reply_to_send_id: int | None = Field(
        default=None,
        description=(
            "Optional original send_id (from get_followups_due or get_sent_history) "
            "to send this email as a same-thread Gmail reply"
        ),
    )
