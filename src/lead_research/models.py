"""Ideal client profile, leads and drafts."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, field_validator


class Criterion(BaseModel):
    name: str = Field(description="Short id, e.g. 'uses_shopify'")
    description: str = Field(description="What must be true, in plain words")
    weight: int = Field(ge=1, le=10)
    required: bool = False


class ICP(BaseModel):
    """What a good-fit customer looks like. Loaded from TOML; see examples/icp.toml."""

    offer: str = Field(description="What we sell, in one or two sentences")
    industries: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=list)
    criteria: list[Criterion]
    min_score: int = Field(60, ge=0, le=100)
    max_leads: int = Field(10, ge=1, le=200)
    exclude_domains: list[str] = Field(default_factory=list)


class Sender(BaseModel):
    """Who the outreach is from. The footer is required by CAN-SPAM and similar laws."""

    name: str
    company: str
    email: str
    postal_address: str
    unsubscribe_hint: str = "Reply 'unsubscribe' and I won't write again."


def normalise_domain(value: str) -> str:
    """``https://www.Acme.com/about`` -> ``acme.com``: how domains are compared everywhere."""
    value = value.strip().lower().removeprefix("https://").removeprefix("http://")
    return value.removeprefix("www.").split("/")[0]


class Candidate(BaseModel):
    name: str
    domain: str
    found_at: str = Field(description="URL where the company was found")

    @field_validator("domain")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return normalise_domain(value)


class Evidence(BaseModel):
    fact: str
    source_url: str
    quote: str = Field(description="Exact words from the page that support the fact")


class CompanyProfile(BaseModel):
    name: str
    domain: str
    summary: str
    industry: str | None = None
    location: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    contact_email: str | None = Field(
        None, description="A role address (hello@, sales@) published on the company's own site"
    )


class CriterionResult(BaseModel):
    name: str
    met: bool | None = Field(description="True, False, or null when the evidence does not say")
    evidence_index: int | None = Field(None, description="Index into the evidence list")


class Judgement(BaseModel):
    results: list[CriterionResult]
    explanation: str


class Scored(BaseModel):
    profile: CompanyProfile
    score: int
    breakdown: list[CriterionResult]
    explanation: str
    qualified: bool
    disqualified_by: str | None = None


class FollowUp(BaseModel):
    days_after: int = Field(ge=2, le=30)
    body: str


class OutreachDraft(BaseModel):
    subject: str = Field(max_length=120)
    body: str
    follow_ups: list[FollowUp] = Field(default_factory=list, max_length=3)


class Email(BaseModel):
    """Exactly what will be sent. Approval binds to a hash of this object."""

    to: str
    subject: str
    body: str
    lead_domain: str
    sequence_step: int = 0
    send_after_days: int = 0


class LeadStatus(StrEnum):
    NEW = "new"
    QUALIFIED = "qualified"
    DISQUALIFIED = "disqualified"
    CONTACTED = "contacted"
    REPLIED = "replied"
    UNSUBSCRIBED = "unsubscribed"
    BOUNCED = "bounced"
