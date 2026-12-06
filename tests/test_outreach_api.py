# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Outreach: consent per channel, who gets a campaign message and why others are skipped, dry run
against a real send, sending twice, the dispatcher (email through a fake sender, the log provider,
retries, paced AI calls), the unsubscribe link, templates, permissions, tenancy and configuration.
Each API test runs as the superuser and as a plain role, where row level security applies.
"""

import re
import uuid
from dataclasses import dataclass
from typing import Any, cast

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.core.config import Settings
from app.core.errors import ConflictError
from app.core.mailer import Email
from app.modules.outreach.dispatcher import Dispatcher, DispatchReport
from app.modules.outreach.models import OutreachMessage
from app.modules.outreach.rendering import (
    UnsubscribeTarget,
    read_unsubscribe_token,
    skip_reason,
    unsubscribe_token,
)
from app.modules.voice.models import VoiceCall
from app.modules.voice.service import VoiceCallService
from tests.conftest import AppRole
from tests.test_config import SAFE_PRODUCTION, make, production
from tests.test_flows_api import superuser
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    VIEWER,
    api,
    call,
    give_crm_role,
    ok,
    world,
)
from tests.test_lead_audiences_api import add_members, make_list
from tests.test_lead_campaigns_api import act, campaign
from tests.test_leads_api import Setup, add, make_project, site  # noqa: F401  (fixtures)
from tests.test_voice_api import SarvamClientStub, enable_sarvam

URL = "postgresql+asyncpg://u:p@localhost/db"


# --- helpers -------------------------------------------------------------------------------------


async def lead(
    api: AsyncClient,
    site: Setup,
    phone: str | None,
    first_name: str,
    email: str | None = None,
    who: str = ADMIN,
) -> str:
    extra: dict[str, Any] = {"first_name": first_name, "last_name": "Rao"}
    if email:
        extra["email"] = email
    _, made = await add(api, site, phone=phone, who=who, **extra)
    return str(made["lead_id"])


async def consent(
    api: AsyncClient,
    site: Setup,
    lead_id: str,
    channel: str,
    status: str | None,
    who: str = ADMIN,
    **extra: Any,
) -> Response:
    body = {"channel": channel, "status": status, **extra}
    return await call(api, "PUT", site.path(f"/leads/{lead_id}/consents"), who, json=body)


async def consents(api: AsyncClient, site: Setup, lead_id: str, who: str = ADMIN) -> Any:
    response = await call(api, "GET", site.path(f"/leads/{lead_id}/consents"), who)
    return {c["channel"]: c for c in (await ok(response))["channels"]}


async def template(
    api: AsyncClient,
    site: Setup,
    *,
    channel: str = "whatsapp",
    name: str = "Open house invite",
    body: str = "Hi {first_name}, {project_name} opens its show flat on Sunday. {owner_name}",
    subject: str | None = None,
    who: str = ADMIN,
    status: int = 201,
) -> Any:
    data: dict[str, Any] = {"name": name, "channel": channel, "body": body}
    if subject is not None:
        data["subject"] = subject
    response = await call(api, "POST", site.path("/message-templates"), who, json=data)
    return await ok(response, status)


async def send(
    api: AsyncClient,
    site: Setup,
    campaign_id: str,
    channel: str,
    template_id: str | None = None,
    *,
    dry_run: bool = False,
    who: str = ADMIN,
) -> Response:
    body: dict[str, Any] = {"channel": channel, "dry_run": dry_run}
    if template_id is not None:
        body["template_id"] = template_id
    return await call(api, "POST", site.path(f"/lead-campaigns/{campaign_id}/send"), who, json=body)


async def messages(
    api: AsyncClient, site: Setup, campaign_id: str, query: str = "", who: str = ADMIN
) -> Any:
    path = site.path(f"/lead-campaigns/{campaign_id}/messages{query}")
    return await ok(await call(api, "GET", path, who))


def app_of(api: AsyncClient) -> FastAPI:
    return cast(FastAPI, cast(ASGITransport, api._transport).app)


class Outbox:
    """A fake email sender. Addresses in ``failing`` fail every time; ``fail_first`` fails the
    first that many sends."""

    def __init__(self, failing: frozenset[str] = frozenset(), fail_first: int = 0) -> None:
        self.sent: list[Email] = []
        self.failing = failing
        self.fail_first = fail_first

    async def send(self, email: Email) -> None:
        if email.to in self.failing or self.fail_first:
            self.fail_first = max(0, self.fail_first - 1)
            raise OSError("the mail server is down")
        self.sent.append(email)


class Attempt:
    is_success = True

    def __init__(self, n: int) -> None:
        self.n = n

    def json(self) -> dict[str, str]:
        return {"attempt_id": f"sarvam-attempt-{self.n}"}


class SarvamPerCall(SarvamClientStub):
    """Like the voice tests' stub, but Sarvam gives every call its own attempt id."""

    async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> Any:
        self.requests.append({"url": url, "json": json, "headers": headers})
        return Attempt(len(self.requests))


@dataclass
class People:
    """a: phone, email, WhatsApp and calls opted in. b: phone only, nothing recorded. c: email only,
    email opted out. d: archived after the start. e: email only, nothing recorded."""

    a: str
    b: str
    c: str
    d: str
    e: str
    campaign: str


async def people(api: AsyncClient, site: Setup) -> People:
    a = await lead(api, site, "+919876501001", "Asha", "asha@example.com")
    b = await lead(api, site, "+919876501002", "Bala")
    c = await lead(api, site, None, "Chitra", "chitra@example.com")
    d = await lead(api, site, "+919876501004", "Dev", "dev@example.com")
    e = await lead(api, site, None, "Esha", "esha@example.com")
    await ok(await consent(api, site, a, "whatsapp", "opted_in"))
    await ok(await consent(api, site, a, "call", "opted_in"))
    await ok(await consent(api, site, c, "email", "opted_out", note="Asked on the phone"))
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a, b, c, d, e])
    planned = await campaign(api, site, audience={"include_lists": [expo["id"]]})
    started = await ok(await act(api, site, planned, "start"))
    archive = {"action": "archive", "lead_ids": [d]}
    await ok(await call(api, "POST", site.path("/leads/actions"), ADMIN, json=archive))
    return People(a, b, c, d, e, started["id"])


async def stored(session: AsyncSession, app_role: AppRole, **where: Any) -> list[OutreachMessage]:
    async with superuser(session, app_role):
        rows = await session.scalars(select(OutreachMessage).filter_by(**where))
        return list(rows)


async def dispatch(
    session: AsyncSession, app_role: AppRole, settings: Settings, sender: Any
) -> Any:
    """What ``app.cli send-messages`` does, on the test session: as a role that sees every
    organization, with everything queued made due now."""
    async with superuser(session, app_role):
        await session.execute(
            update(OutreachMessage)
            .where(OutreachMessage.status == "queued")
            .values(next_attempt_at=OutreachMessage.queued_at)
        )
        return await Dispatcher(session, settings, sender).run()


# --- who may be messaged -------------------------------------------------------------------------


def test_the_consent_rule_per_channel() -> None:
    def reason(channel: str, consent: str | None, **kw: Any) -> str | None:
        facts = {"usable": True, "phone": "+919876500000", "email": "x@example.com", **kw}
        return skip_reason(channel, consent=consent, **facts)

    # WhatsApp and calls need a recorded yes; SMS and email go out unless the lead said no.
    for channel in ("whatsapp", "call"):
        assert reason(channel, None) == "no_consent"
        assert reason(channel, "opted_in") is None
        assert reason(channel, "opted_out") == "opted_out"
    for channel in ("sms", "email"):
        assert reason(channel, None) is None
        assert reason(channel, "opted_out") == "opted_out"
    assert reason("sms", None, phone=None) == "no_phone"
    assert reason("email", None, email=None) == "no_email"
    assert reason("email", "opted_in", usable=False) == "lead_unavailable"


async def test_consents_are_recorded_per_channel_and_logged(api: AsyncClient, site: Setup) -> None:
    a = await lead(api, site, "+919876501001", "Asha")
    before = await consents(api, site, a)
    assert list(before) == ["whatsapp", "sms", "email", "call"]
    assert all(c["status"] is None for c in before.values())  # nobody asked yet

    await ok(await consent(api, site, a, "whatsapp", "opted_in", source="form", note="Website"))
    after = await consents(api, site, a)
    assert after["whatsapp"]["status"] == "opted_in"
    assert (after["whatsapp"]["source"], after["whatsapp"]["note"]) == ("form", "Website")
    assert after["whatsapp"]["changed_by_name"] == "Admin Person"
    assert after["sms"]["status"] is None
    cleared = await ok(await consent(api, site, a, "whatsapp", None))
    assert cleared["channels"][0]["status"] is None

    bad = await consent(api, site, a, "whatsapp", "opted_in", source="unsubscribe_link")
    assert bad.status_code == 422  # only the person's own link records that
    detail = await ok(await call(api, "GET", site.path(f"/leads/{a}?include=activities")))
    details = [entry["detail"] for entry in detail["activities"]]
    assert "Consent: WhatsApp: opted in (from a form). Note: Website" in details
    assert "Consent: WhatsApp: not asked (cleared)" in details


async def test_dry_runs_count_who_gets_each_channel_and_write_nothing(
    api: AsyncClient, site: Setup
) -> None:
    p = await people(api, site)
    whatsapp = await template(api, site)
    sms = await template(api, site, channel="sms", name="SMS invite")
    email = await template(
        api, site, channel="email", name="Email invite", subject="Visit {project_name}"
    )
    expected = {
        ("whatsapp", whatsapp["id"]): (1, {"no_consent": 3, "lead_unavailable": 1}, "log"),
        ("sms", sms["id"]): (2, {"no_phone": 2, "lead_unavailable": 1}, "log"),
        (
            "email",
            email["id"],
        ): (2, {"no_email": 1, "opted_out": 1, "lead_unavailable": 1}, "console"),
        ("call", None): (1, {"no_consent": 3, "lead_unavailable": 1}, None),
    }
    for (channel, template_id), (will, skipped, delivery) in expected.items():
        result = await ok(await send(api, site, p.campaign, channel, template_id, dry_run=True))
        assert result["dry_run"] is True
        assert (result["will_send"], result["skipped"]) == (will, skipped), channel
        assert (result["already_sent"], result["delivery"]) == (0, delivery), channel
    nothing = await messages(api, site, p.campaign)
    assert nothing["summary"] == []
    assert nothing["items"] == []
    # A real call needs Sarvam: not set up here.
    refused = await send(api, site, p.campaign, "call")
    assert refused.status_code == 409
    assert refused.json()["error"]["message"] == "AI calling is not set up on this server."


async def test_sending_queues_once_per_member_and_twice_queues_nothing_new(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    p = await people(api, site)
    whatsapp = await template(api, site)
    first = await ok(await send(api, site, p.campaign, "whatsapp", whatsapp["id"]))
    assert (first["will_send"], first["sent_now"], first["still_queued"]) == (1, 1, 0)
    assert first["skipped"] == {"no_consent": 3, "lead_unavailable": 1}

    again = await ok(await send(api, site, p.campaign, "whatsapp", whatsapp["id"]))
    assert (again["will_send"], again["sent_now"], again["already_sent"]) == (0, 0, 1)
    assert len(await stored(session, app_role, channel="whatsapp")) == 5  # one row per member

    # The log provider wrote it to the log and marked it delivered; nothing left the server.
    (delivered,) = await stored(session, app_role, channel="whatsapp", status="delivered")
    assert str(delivered.lead_id) == p.a
    assert (delivered.provider, delivered.to_address) == ("log", "+919876501001")
    assert delivered.body == "Hi Asha, Cedar opens its show flat on Sunday. our team"

    # A member skipped before is looked at again: Bala agrees to WhatsApp, so the next send
    # reaches Bala only.
    await ok(await consent(api, site, p.b, "whatsapp", "opted_in"))
    third = await ok(await send(api, site, p.campaign, "whatsapp", whatsapp["id"]))
    assert (third["will_send"], third["sent_now"], third["already_sent"]) == (1, 1, 1)
    assert third["skipped"] == {"no_consent": 2, "lead_unavailable": 1}

    sms = await template(api, site, channel="sms", name="SMS invite")
    texts = await ok(await send(api, site, p.campaign, "sms", sms["id"]))
    assert (texts["will_send"], texts["sent_now"]) == (2, 2)

    page = await messages(api, site, p.campaign)
    summary = {s["channel"]: s for s in page["summary"]}
    assert (summary["whatsapp"]["delivered"], summary["whatsapp"]["skipped"]) == (2, 3)
    assert summary["sms"]["delivered"] == 2
    assert page["sent_from_app"] == {"sent": 4, "delivered": 4}
    skipped = {
        (m["lead_name"], m["channel"]): m["skip_reason"]
        for m in page["items"]
        if m["status"] == "skipped"
    }
    assert skipped[("Chitra Rao", "whatsapp")] == "no_consent"
    assert skipped[("Dev Rao", "sms")] == "lead_unavailable"
    assert skipped[("Esha Rao", "sms")] == "no_phone"
    assert all(m["lead_number"].startswith("LD-") for m in page["items"])
    assert not {"body", "to_address", "subject"} & set(page["items"][0])

    # Pages follow a cursor.
    first_page = await messages(api, site, p.campaign, "?limit=3")
    assert len(first_page["items"]) == 3
    rest = await messages(api, site, p.campaign, f"?limit=50&cursor={first_page['next_cursor']}")
    seen = [m["id"] for m in first_page["items"]] + [m["id"] for m in rest["items"]]
    assert len(seen) == len(set(seen)) == 10
    assert rest["next_cursor"] is None
    only = await messages(api, site, p.campaign, "?status=skipped&channel=sms")
    assert {m["skip_reason"] for m in only["items"]} == {"no_phone", "lead_unavailable"}


async def test_email_goes_through_the_sender_with_a_working_unsubscribe_link(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    p = await people(api, site)
    outbox = Outbox()
    app_of(api).state.email_sender = outbox
    email = await template(
        api,
        site,
        channel="email",
        name="Show flat",
        subject="{first_name}, a visit to {project_name}",
        body="Hi {first_name},\nThe show flat is open this weekend.\n{owner_name}",
    )
    result = await ok(await send(api, site, p.campaign, "email", email["id"]))
    assert (result["will_send"], result["sent_now"], result["delivery"]) == (2, 2, "console")
    assert sorted(m.to for m in outbox.sent) == ["asha@example.com", "esha@example.com"]
    asha = next(m for m in outbox.sent if m.to == "asha@example.com")
    assert asha.subject == "Asha, a visit to Cedar"
    assert asha.text.startswith("Hi Asha,\nThe show flat is open this weekend.\nour team")
    assert "you enquired about Cedar" in asha.text
    found = re.search(r"http://localhost:5173/unsubscribe/([A-Za-z0-9_-]+)", asha.text)
    assert found is not None
    token = found.group(1)

    # The public page: no sign-in, the project's name and nothing about the person.
    check = await ok(await call(api, "GET", f"/unsubscribe/{token}", None))
    assert check == {"project_name": "Cedar", "unsubscribed": False}
    done = await ok(await call(api, "POST", f"/unsubscribe/{token}", None))
    assert done == {"project_name": "Cedar", "unsubscribed": True}
    assert (await ok(await call(api, "POST", f"/unsubscribe/{token}", None)))["unsubscribed"]
    recorded = (await consents(api, site, p.a))["email"]
    assert (recorded["status"], recorded["source"]) == ("opted_out", "unsubscribe_link")
    assert recorded["changed_by_name"] is None

    forged = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
    assert (await call(api, "GET", f"/unsubscribe/{forged}", None)).status_code == 404
    assert (await call(api, "POST", "/unsubscribe/not-a-token", None)).status_code == 422

    # Anonymising the lead erases the address and the text it was sent; the row stays.
    erase = {"action": "anonymise", "lead_ids": [p.a]}
    await ok(await call(api, "POST", site.path("/leads/actions"), ADMIN, json=erase))
    (scrubbed,) = await stored(session, app_role, lead_id=uuid.UUID(p.a), channel="email")
    assert (scrubbed.status, scrubbed.to_address, scrubbed.body) == ("sent", None, None)


async def test_a_failed_email_is_tried_again_on_the_next_runs(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    p = await people(api, site)
    down = Outbox(failing=frozenset({"esha@example.com"}))
    app_of(api).state.email_sender = down
    email = await template(api, site, channel="email", name="Mail", subject="Hello")
    result = await ok(await send(api, site, p.campaign, "email", email["id"]))
    assert (result["sent_now"], result["still_queued"]) == (1, 1)
    (waiting,) = await stored(session, app_role, status="queued")
    assert (waiting.attempts, waiting.error) == (
        1,
        "Attempt 1 failed (OSError); trying again soon.",
    )
    assert waiting.next_attempt_at > waiting.queued_at

    settings = app_of(api).state.settings
    second = await dispatch(session, app_role, settings, down)
    assert (second.sent, second.retrying, second.failed) == (0, 1, 0)
    back = Outbox()
    third = await dispatch(session, app_role, settings, back)
    assert (third.sent, third.retrying) == (1, 0)
    assert [m.to for m in back.sent] == ["esha@example.com"]
    (esha,) = await stored(session, app_role, lead_id=uuid.UUID(p.e), channel="email")
    assert (esha.status, esha.attempts, esha.error) == ("sent", 3, None)
    assert (await dispatch(session, app_role, settings, back)).text().startswith("Sent 0,")
    summary = {s["channel"]: s for s in (await messages(api, site, p.campaign))["summary"]}
    assert (summary["email"]["sent"], summary["email"]["failed"]) == (2, 0)


def test_the_third_failed_attempt_is_the_last() -> None:
    row = OutreachMessage(status="queued", attempts=3)
    report = DispatchReport()
    Dispatcher._retry(row, "OSError", report)
    assert (row.status, row.error) == ("failed", "Could not send after 3 attempts (OSError).")
    assert (report.failed, report.retrying) == (1, 0)


def test_the_send_messages_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def done(_settings: Settings) -> str:
        return "Sent 3, failed 0, skipped 1, retrying 0; calls started 0, waiting 0."

    monkeypatch.setattr(cli, "send_messages", done)
    assert cli.main(["send-messages"]) == 0
    assert "Sent 3, failed 0" in capsys.readouterr().out


async def test_calls_are_paced_and_wait_for_the_calling_hours(
    api: AsyncClient,
    site: Setup,
    session: AsyncSession,
    app_role: AppRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = await people(api, site)
    await ok(await consent(api, site, p.b, "call", "opted_in"))
    enable_sarvam(api, monkeypatch)
    monkeypatch.setattr("app.modules.voice.provider.httpx.AsyncClient", SarvamPerCall)
    app = app_of(api)
    app.state.settings = app.state.settings.model_copy(update={"outreach_max_calls_per_run": 1})
    settings = app.state.settings

    queued = await ok(await send(api, site, p.campaign, "call"))
    # Calls are never placed during the request: the dispatcher paces them.
    assert (queued["will_send"], queued["sent_now"], queued["still_queued"]) == (2, 0, 2)
    assert queued["delivery"] == "sarvam"

    def closed(_self: VoiceCallService, _project: object) -> None:
        raise ConflictError("outside the window")

    monkeypatch.setattr(VoiceCallService, "_check_call_window", closed)
    night = await dispatch(session, app_role, settings, Outbox())
    assert (night.calls_started, night.calls_waiting) == (0, 2)
    assert SarvamClientStub.requests == []
    assert len(await stored(session, app_role, channel="call", status="queued")) == 2

    monkeypatch.setattr(VoiceCallService, "_check_call_window", lambda _self, _project: None)
    morning = await dispatch(session, app_role, settings, Outbox())
    assert morning.calls_started == 1  # at most OUTREACH_MAX_CALLS_PER_RUN per run
    assert len(SarvamClientStub.requests) == 1
    (placed,) = await stored(session, app_role, channel="call", status="sent")
    assert placed.provider == "sarvam"
    async with superuser(session, app_role):
        voice = await session.scalar(
            select(VoiceCall).where(VoiceCall.id == uuid.UUID(placed.provider_message_id or ""))
        )
    assert voice is not None
    assert voice.idempotency_key == f"outreach-{placed.id}"
    assert voice.status == "ringing"

    later = await dispatch(session, app_role, settings, Outbox())
    assert later.calls_started == 1
    assert len(await stored(session, app_role, channel="call", status="sent")) == 2
    assert len(SarvamClientStub.requests) == 2


# --- templates -----------------------------------------------------------------------------------


async def test_template_rules(api: AsyncClient, site: Setup) -> None:
    made = await template(api, site)
    assert (made["channel"], made["version"], made["archived"]) == ("whatsapp", 1, False)
    unknown = await template(
        api, site, name="Price", body="Hi {first_name}, now {price}!", status=422
    )
    assert unknown["error"]["message"] == (
        "Unknown placeholder {price}. Use only {first_name}, {last_name}, {project_name}, "
        "{owner_name}, {project_city}, {project_address}, {visit_date}, {visit_time}, "
        "{visit_host}."
    )
    clash = await template(api, site, name="  OPEN house INVITE ", status=409)
    assert clash["error"]["message"] == "A template with this name already exists."
    no_subject = await template(api, site, channel="email", name="Mail", status=422)
    assert no_subject["error"]["code"] == "validation_error"
    sms_subject = await template(api, site, channel="sms", name="Text", subject="Hi", status=422)
    assert sms_subject["error"]["code"] == "validation_error"

    path = site.path(f"/message-templates/{made['id']}")
    changed = await ok(
        await call(api, "PATCH", path, json={"version": 1, "body": "Hello {first_name}"})
    )
    assert (changed["version"], changed["body"]) == (2, "Hello {first_name}")
    stale = await call(api, "PATCH", path, json={"version": 1, "name": "Late"})
    assert stale.status_code == 409
    bad = await call(api, "PATCH", path, json={"version": 2, "body": "Hi {name}"})
    assert bad.status_code == 422
    archived = await ok(await call(api, "PATCH", path, json={"version": 2, "archived": True}))
    assert archived["archived"] is True
    listed = await ok(await call(api, "GET", site.path("/message-templates")))
    assert listed["items"] == []
    shelf = await ok(await call(api, "GET", site.path("/message-templates?archived=true")))
    assert [t["name"] for t in shelf["items"]] == ["Open house invite"]
    assert shelf["items"][0]["created_by_name"] == "Admin Person"

    # Preview: sample values, then a real lead's; an email shows the footer it will carry.
    sample = await ok(
        await call(
            api, "POST", site.path("/message-templates/preview"),
            json={"channel": "sms", "body": "Hi {first_name} from {owner_name} at {project_name}"},
        )
    )  # fmt: skip
    assert sample == {
        "channel": "sms",
        "subject": None,
        "body": "Hi Asha from Admin Person at Cedar",
        "sample": True,
    }
    bala = await lead(api, site, "+919876501002", "Bala")
    mail = await template(
        api,
        site,
        channel="email",
        name="Mail",
        subject="For {first_name}",
        body="Dear {first_name}",
    )
    real = await ok(
        await call(
            api, "POST", site.path("/message-templates/preview"),
            json={"template_id": mail["id"], "lead_id": bala},
        )
    )  # fmt: skip
    assert real["subject"] == "For Bala"
    assert real["body"].startswith("Dear Bala\n\n--\n")
    assert "(unsubscribe link)" in real["body"]
    assert real["sample"] is False
    wrong = await call(
        api, "POST", site.path("/message-templates/preview"),
        json={"channel": "sms", "body": "{discount}"},
    )  # fmt: skip
    assert wrong.status_code == 422


async def test_what_can_send(api: AsyncClient, site: Setup) -> None:
    p = await people(api, site)
    whatsapp = await template(api, site)
    sms = await template(api, site, channel="sms", name="Text")
    wrong = await send(api, site, p.campaign, "whatsapp", sms["id"])
    assert wrong.status_code == 422
    assert wrong.json()["error"]["message"] == "This is a SMS template: choose a WhatsApp one."
    assert (await send(api, site, p.campaign, "whatsapp")).status_code == 422  # needs a template
    no_template = await send(api, site, p.campaign, "call", whatsapp["id"])
    assert no_template.status_code == 422  # a call has none

    path = site.path(f"/message-templates/{whatsapp['id']}")
    await ok(await call(api, "PATCH", path, json={"version": 1, "archived": True}))
    shelved = await send(api, site, p.campaign, "whatsapp", whatsapp["id"])
    assert shelved.status_code == 409

    draft = await campaign(api, site, name="Not started")
    not_running = await send(api, site, draft["id"], "sms", sms["id"], dry_run=True)
    assert not_running.status_code == 409
    assert "running" in not_running.json()["error"]["message"]
    ads = await campaign(
        api, site, name="Ads", kind="acquisition", channels=["google_ads"], tracking_name="Ads"
    )
    assert (await send(api, site, ads["id"], "sms", sms["id"])).status_code == 409
    missing = await send(api, site, str(uuid.uuid4()), "sms", sms["id"])
    assert missing.status_code == 404


# --- permissions and tenancy ---------------------------------------------------------------------


async def test_permissions(api: AsyncClient, site: Setup) -> None:
    p = await people(api, site)
    whatsapp = await template(api, site)
    templates = site.path("/message-templates")
    # Templates: seeing needs marketing:view, changing marketing:campaign.
    assert (await call(api, "GET", templates, SALES)).status_code == 403
    assert (await call(api, "GET", templates, VIEWER)).status_code == 200
    assert (await template(api, site, name="Viewer's", who=VIEWER, status=403)) is not None
    assert (await template(api, site, name="PM's", who=PM))["name"] == "PM's"
    # Sending needs marketing:campaign; the messages need marketing:view.
    assert (
        await send(api, site, p.campaign, "whatsapp", whatsapp["id"], who=VIEWER)
    ).status_code == 403
    assert (
        await send(api, site, p.campaign, "whatsapp", whatsapp["id"], who=SALES)
    ).status_code == 403
    await ok(await send(api, site, p.campaign, "whatsapp", whatsapp["id"], who=PM))
    path = site.path(f"/lead-campaigns/{p.campaign}/messages")
    assert (await call(api, "GET", path, SALES)).status_code == 403
    # A marketing executive sees the counts and the rows, but names only of leads they may open.
    await give_crm_role(api, VIEWER, "marketing_executive")
    seen = await messages(api, site, p.campaign, who=VIEWER)
    assert seen["sent_from_app"]["sent"] == 1
    assert {m["lead_name"] for m in seen["items"]} == {None}
    assert "Asha Rao" in {m["lead_name"] for m in (await messages(api, site, p.campaign))["items"]}

    # Consents: reading needs sales:view and a lead the caller may open; changing sales:edit.
    await give_crm_role(api, VIEWER, "presales")  # sales access, but only their own leads
    assert (await call(api, "GET", site.path(f"/leads/{p.a}/consents"), VIEWER)).status_code == 404
    await give_crm_role(api, VIEWER, "marketing_executive")  # no sales:edit
    assert (await consent(api, site, p.a, "sms", "opted_out", who=VIEWER)).status_code == 403
    assert (await consent(api, site, p.a, "sms", "opted_out", who=SALES)).status_code == 404
    own = await lead(api, site, "+919876501009", "Gita", who=SALES)
    assert (await consent(api, site, own, "sms", "opted_out", who=SALES)).status_code == 200
    assert (await consents(api, site, own, who=SALES))["sms"]["status"] == "opted_out"
    # An archived lead's consent does not change.
    assert (await consent(api, site, p.d, "sms", "opted_out")).status_code == 409


async def test_another_organization_sees_nothing(api: AsyncClient, site: Setup) -> None:
    p = await people(api, site)
    whatsapp = await template(api, site)
    for method, path in (
        ("GET", site.path("/message-templates")),
        ("GET", site.path(f"/message-templates/{whatsapp['id']}")),
        ("GET", site.path(f"/leads/{p.a}/consents")),
        ("GET", site.path(f"/lead-campaigns/{p.campaign}/messages")),
    ):
        assert (await call(api, method, path, BETA)).status_code == 404, path
    own = await make_project(api, "birch", who=BETA)
    foreign = f"/projects/{own}/message-templates/{whatsapp['id']}"
    assert (await call(api, "GET", foreign, BETA)).status_code == 404
    taken = await call(
        api, "POST", f"/projects/{own}/lead-campaigns/{p.campaign}/send", BETA,
        json={"channel": "whatsapp", "template_id": whatsapp["id"]},
    )  # fmt: skip
    assert taken.status_code == 404
    # A template of another project of the same organization cannot be used.
    elm = Setup(await make_project(api, "elm"), site.source)
    elsewhere = await template(api, elm, name="Elm invite")
    other = await send(api, site, p.campaign, "whatsapp", elsewhere["id"])
    assert other.status_code == 422


def test_unsubscribe_tokens_are_signed() -> None:
    target = UnsubscribeTarget(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    token = unsubscribe_token("current-secret", target)
    assert read_unsubscribe_token(["current-secret"], token) == target
    # A rotated secret still reads old links; an unknown one does not.
    assert read_unsubscribe_token(["new-secret", "current-secret"], token) == target
    assert read_unsubscribe_token(["other-secret"], token) is None
    assert read_unsubscribe_token(["current-secret"], token[:-1]) is None
    assert read_unsubscribe_token(["current-secret"], "!!!") is None


# --- configuration -------------------------------------------------------------------------------


def test_the_log_provider_is_for_development_only() -> None:
    local = make(database_url=URL, environment="local")
    assert (local.outreach_provider("whatsapp"), local.outreach_provider("sms")) == ("log", "log")
    blank = make(database_url=URL, outreach_whatsapp_provider="")
    assert blank.outreach_whatsapp_provider is None
    # Unset in production: the channel is simply not set up.
    assert production().outreach_provider("whatsapp") is None
    for name in ("outreach_whatsapp_provider", "outreach_sms_provider"):
        with pytest.raises(ValidationError, match=name.upper()):
            production(**{name: "log"})
    with pytest.raises(ValidationError):
        make(database_url=URL, outreach_sms_provider="twilio")
    assert SAFE_PRODUCTION["environment"] == "production"
