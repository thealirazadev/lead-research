"""One-way sync from the local CRM into HubSpot (CRM API v3, associations v4).

The local CRM stays the source of truth for what may be sent; HubSpot is where the sales team
works. ``sync`` is idempotent: it looks companies and contacts up by domain and email before
creating them, stores the HubSpot ids locally, and logs each sent email as a note once.

It needs a private app token with the ``crm.objects.companies.read/write``,
``crm.objects.contacts.read/write`` and ``crm.objects.notes.write`` scopes (HubSpot calls notes
part of the contacts scope set on some plans). Rate limits (429) are retried with backoff by
``teamcore.http``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from teamcore import IntegrationError, Tracer
from teamcore.http import request

from .crm import CRM
from .models import LeadStatus

# HubSpot's built-in contact property hs_lead_status.
LEAD_STATUS = {
    LeadStatus.QUALIFIED: "NEW",
    LeadStatus.CONTACTED: "ATTEMPTED_TO_CONTACT",
    LeadStatus.REPLIED: "CONNECTED",
    LeadStatus.UNSUBSCRIBED: "UNQUALIFIED",
    LeadStatus.BOUNCED: "UNQUALIFIED",
}


class HubSpot:
    BASE_URL = "https://api.hubapi.com"

    def __init__(
        self,
        token: str,
        *,
        client: httpx.AsyncClient | None = None,
        base_url: str = BASE_URL,
        max_retries: int = 4,
    ) -> None:
        if not token:
            raise ValueError("a HubSpot private app token is required")
        self._client = client or httpx.AsyncClient(timeout=20)
        self._owns_client = client is None
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self._retries = max_retries

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        idempotent: bool | None = None,
    ) -> Any:
        """Creating calls (POST) are not retried once they may have reached HubSpot, so a
        timeout can never create a second company, contact or note (``teamcore.http``)."""
        response = await request(
            self._client,
            method,
            self._base + path,
            service="hubspot",
            max_retries=self._retries,
            idempotent=idempotent,
            headers=self._headers,
            json=body,
        )
        return response.json() if response.content else {}

    async def _find(self, object_type: str, prop: str, value: str) -> str | None:
        body = {
            "filterGroups": [
                {"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}
            ],
            "properties": [prop],
            "limit": 1,
        }
        found = await self._call(
            "POST", f"/crm/v3/objects/{object_type}/search", body, idempotent=True
        )
        results = found.get("results") or []
        return str(results[0]["id"]) if results else None

    async def _create(self, object_type: str, properties: dict[str, str]) -> str:
        created = await self._call(
            "POST", f"/crm/v3/objects/{object_type}", {"properties": properties}
        )
        return str(created["id"])

    async def associate(self, from_type: str, from_id: str, to_type: str, to_id: str) -> None:
        await self._call(
            "PUT", f"/crm/v4/objects/{from_type}/{from_id}/associations/default/{to_type}/{to_id}"
        )

    async def upsert_company(self, name: str, domain: str) -> str:
        found = await self._find("companies", "domain", domain)
        return found or await self._create("companies", {"name": name, "domain": domain})

    async def upsert_contact(self, email: str, company_id: str) -> str:
        contact_id = await self._find("contacts", "email", email)
        if contact_id is None:
            contact_id = await self._create("contacts", {"email": email})
        await self.associate("contact", contact_id, "company", company_id)
        return contact_id

    async def set_lead_status(self, contact_id: str, status: str) -> None:
        await self._call(
            "PATCH",
            f"/crm/v3/objects/contacts/{contact_id}",
            {"properties": {"hs_lead_status": status}},
            idempotent=True,  # setting a property to a value
        )

    async def add_note(
        self, body: str, when: datetime, company_id: str, contact_id: str | None
    ) -> str:
        note_id = await self._create(
            "notes",
            {"hs_note_body": body, "hs_timestamp": when.astimezone(UTC).isoformat()},
        )
        await self.associate("note", note_id, "company", company_id)
        if contact_id:
            await self.associate("note", note_id, "contact", contact_id)
        return note_id


@dataclass
class SyncReport:
    companies: int = 0
    statuses: int = 0
    notes: int = 0
    errors: list[str] = field(default_factory=list)


def _lead_note(lead: dict[str, Any]) -> str:
    profile = lead.get("profile") or "{}"
    explanation = json.loads(profile).get("explanation", "") if isinstance(profile, str) else ""
    return f"Lead research score {lead.get('score')}/100. {explanation}".strip()


def _email_note(email: dict[str, Any]) -> str:
    step = "first email" if email["step"] == 0 else f"follow-up {email['step']}"
    return (
        f"Outreach {step} sent to {email['recipient']}\n"
        f"Subject: {email['subject']}\n\n{email['body']}"
    )


async def sync(hubspot: HubSpot, crm: CRM, tracer: Tracer | None = None) -> SyncReport:
    """Push new leads, status changes and sent emails. One failure doesn't stop the rest."""
    tracer = tracer or Tracer(service="lead-research")
    report = SyncReport()
    for lead in crm.hubspot_new():
        with tracer.span("hubspot_lead", domain=lead["domain"]):
            try:
                company = await hubspot.upsert_company(lead["name"], lead["domain"])
                contact = None
                if lead["contact_email"]:
                    contact = await hubspot.upsert_contact(lead["contact_email"], company)
                await hubspot.add_note(_lead_note(lead), datetime.now(UTC), company, contact)
                crm.set_hubspot_ids(lead["domain"], company, contact)
                report.companies += 1
            except IntegrationError as exc:
                report.errors.append(f"{lead['domain']}: {exc}")
    for lead in crm.hubspot_changed():
        status = LEAD_STATUS.get(LeadStatus(lead["status"]))
        if status is None:
            continue
        try:
            await hubspot.set_lead_status(lead["hubspot_contact_id"], status)
            crm.set_hubspot_status(lead["domain"], lead["status"])
            report.statuses += 1
        except IntegrationError as exc:
            report.errors.append(f"{lead['domain']}: {exc}")
    for email in crm.hubspot_emails():
        try:
            note = await hubspot.add_note(
                _email_note(email),
                datetime.fromisoformat(email["sent_at"]),
                email["hubspot_company_id"],
                email["hubspot_contact_id"],
            )
            crm.set_hubspot_note(email["id"], note)
            report.notes += 1
        except IntegrationError as exc:
            report.errors.append(f"{email['domain']} email {email['id']}: {exc}")
    return report
