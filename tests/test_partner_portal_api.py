# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
# ruff: noqa: PT018  (compact asserts)
"""The partner portal: a partner reads their own business and nobody else's.

The portal finds the partner from the signed-in login, so these tests are mostly about what a
login must never reach: another partner's leads or commission, a staff screen, or anything when
no partner is linked to it. Each test runs as the superuser and as a plain role, where row level
security really applies.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from tests import test_inventory_api as inventory
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import Outbox
from tests.test_partners_api import (  # noqa: F401  (the sign-in fixture and helpers are shared)
    ADMIN,
    BETA,
    PM,
    VIEWER,
    _book,
    _lead_for,
    api,
    call,
    create,
    ok,
    user_id,
)

CP1, CP2 = "cp1@acme.test", "cp2@acme.test"
PORTAL = ("/partner-portal/me", "/partner-portal/summary")
LISTS = ("/partner-portal/leads", "/partner-portal/commissions")


@pytest.fixture
async def world(identity: IdentityService) -> None:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", ADMIN),
        (acme, "Project manager", PM),
        (acme, "Viewer", VIEWER),
        (acme, "Channel Partner", CP1),
        (acme, "Channel Partner", CP2),
        (beta, "Administrator", BETA),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
            password=GOOD_PASSWORD, context=SYSTEM,
        )  # fmt: skip


async def link(api: AsyncClient, partner: str, who: str, expect: int = 200) -> Any:
    response = await call(
        api, "PUT", f"/partners/{partner}/portal-user", ADMIN,
        json={"user_id": await user_id(api, who)},
    )  # fmt: skip
    assert response.status_code == expect, response.text
    return response.json()


async def test_a_login_that_is_not_linked_to_a_partner_reads_nothing(api: AsyncClient) -> None:
    for path in (*PORTAL, *LISTS):
        assert (await call(api, "GET", path, CP1)).status_code == 403, path
        assert (await call(api, "GET", path, None)).status_code == 401, path
    # Staff do not hold the partner's own permission, so the portal is not theirs either.
    for path in PORTAL:
        assert (await call(api, "GET", path, ADMIN)).status_code == 403, path  # not linked
        assert (await call(api, "GET", path, PM)).status_code == 403, path
        assert (await call(api, "GET", path, VIEWER)).status_code == 403, path


async def test_staff_link_a_partner_to_a_login_with_the_channel_partner_role(
    api: AsyncClient,
) -> None:
    ravi = await create(api, n=1)
    sita = await create(api, name="Sita Rao", n=2)

    linked = await link(api, ravi["id"], CP1)
    assert linked["portal_user"]["id"] == await user_id(api, CP1)
    assert (await ok(await call(api, "GET", f"/partners/{ravi['id']}")))["portal_user"]["id"]

    # One login is one partner, and one partner is one login.
    assert "already linked" in (await link(api, sita["id"], CP1, 409))["error"]["message"]
    # Linking again replaces the login; only the partner it is linked to now can use it.
    assert (await link(api, ravi["id"], CP2))["portal_user"]["id"] == await user_id(api, CP2)
    # Only someone who holds the Channel Partner role can be linked.
    assert (await link(api, sita["id"], VIEWER, 422))["error"]["code"] == "unprocessable"
    assert (await link(api, sita["id"], PM, 422))["error"]["code"] == "unprocessable"
    missing = await call(
        api,
        "PUT",
        f"/partners/{sita['id']}/portal-user",
        ADMIN,
        json={"user_id": str(uuid.uuid4())},
    )
    assert missing.status_code == 404
    # Another organization's partner is not found.
    assert (
        await call(api, "PUT", f"/partners/{sita['id']}/portal-user", BETA, json={"user_id": None})
    ).status_code == 404

    # Linking is a staff action: a partner, a viewer or a project manager without it cannot.
    body = {"user_id": await user_id(api, CP2)}
    for who in (CP1, VIEWER):
        denied = await call(api, "PUT", f"/partners/{sita['id']}/portal-user", who, json=body)
        assert denied.status_code == 403, who

    cleared = await call(
        api, "PUT", f"/partners/{ravi['id']}/portal-user", ADMIN, json={"user_id": None}
    )
    assert cleared.status_code == 200 and cleared.json()["portal_user"] is None
    assert (await call(api, "GET", "/partner-portal/me", CP2)).status_code == 403  # unlinked again
    log = await call(api, "GET", "/admin/audit-log?category=Partners&limit=100")
    actions = {row["action"] for row in log.json()["items"]}
    assert {"Linked partner portal login", "Cleared partner portal login"} <= actions


async def test_a_partner_cannot_use_a_staff_screen(api: AsyncClient) -> None:
    ravi = await create(api, n=1)
    await link(api, ravi["id"], CP1)
    for path in ("/partners", "/partners/analytics", "/partners/commissions"):
        assert (await call(api, "GET", path, CP1)).status_code == 403, path
    assert (await call(api, "GET", f"/partners/{ravi['id']}", CP1)).status_code == 403


async def test_a_partner_reads_their_own_business_and_not_another_partners(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    inventory._TOKENS.clear()  # the inventory helpers keep their own sign-in tokens
    site = await inventory.build_site(api)
    ravi = await create(api, n=1, commission_percent="2.00")
    sita = await create(api, name="Sita Rao", n=2)
    await link(api, ravi["id"], CP1)
    await link(api, sita["id"], CP2)
    units = list(site.units.values())
    async with inventory.tamper(session, app_role):
        org = str(
            await session.scalar(
                text("select organization_id::text from projects where id = :p"),
                {"p": site.project},
            )
        )
        booked = await _lead_for(session, org, site.project, ravi["id"], visits=1, rating="Booked")
        await _lead_for(session, org, site.project, ravi["id"])
        await _lead_for(session, org, site.project, sita["id"], visits=1)
        await _book(session, org, site.project, booked, units[0])
        for partner, status, net in (
            (ravi["id"], "accrued", "10000.00"),
            (ravi["id"], "paid", "40000.00"),
            (sita["id"], "approved", "99999.00"),
        ):
            await session.execute(
                text(
                    "insert into partner_commissions (id, organization_id, project_id, partner_id, "
                    "gross_amount, net_payable, status) "
                    "values (gen_random_uuid(), :o, :p, :partner, :net, :net, :s)"
                ),
                {"o": org, "p": site.project, "partner": partner, "net": net, "s": status},
            )

    me = await ok(await call(api, "GET", "/partner-portal/me", CP1))
    assert (me["id"], me["partner_code"]) == (ravi["id"], ravi["partner_code"])
    assert "pan_last4" in me and "pan" not in me and "aadhaar_last4" not in me
    assert [p["project_id"] for p in me["projects"]] == [] or all(
        p["project_id"] == site.project for p in me["projects"]
    )

    summary = await ok(await call(api, "GET", "/partner-portal/summary", CP1))
    assert (summary["leads"], summary["site_visit_leads"], summary["booked_leads"]) == (2, 1, 1)
    assert summary["bookings"] == 1
    assert (summary["paid_net"], summary["outstanding_net"]) == ("40000.00", "10000.00")

    leads = await ok(await call(api, "GET", "/partner-portal/leads", CP1))
    assert leads["total"] == 2 and len(leads["items"]) == 2
    assert all(row["phone_masked"].startswith("••••••") for row in leads["items"])
    assert not any("+919" in str(row) for row in leads["items"])  # never the whole number
    assert sum(1 for row in leads["items"] if row["booked"]) == 1

    commissions = await ok(await call(api, "GET", "/partner-portal/commissions", CP1))
    assert commissions["total"] == 2
    assert {row["net_payable"] for row in commissions["items"]} == {"10000.00", "40000.00"}

    # The other partner sees only theirs: nothing of Ravi's, and Ravi's login nothing of Sita's.
    other = await ok(await call(api, "GET", "/partner-portal/summary", CP2))
    assert (other["leads"], other["bookings"], other["outstanding_net"]) == (1, 0, "99999.00")
    theirs = await ok(await call(api, "GET", "/partner-portal/commissions", CP2))
    assert [row["net_payable"] for row in theirs["items"]] == ["99999.00"]
    assert (await ok(await call(api, "GET", "/partner-portal/leads", CP2)))["total"] == 1

    # A client cannot choose the partner: no id is taken from the path, the query or a header.
    ask = await call(api, "GET", "/partner-portal/summary", CP2, params={"partner_id": ravi["id"]})
    assert (await ok(ask))["leads"] == 1


# --- registering leads, projects, statements and notices ----------------------------------------


async def _ready(api: AsyncClient, who: str, n: int, *projects: str, approve: bool = True) -> Any:
    """A partner linked to ``who``, empanelled for ``projects`` and (by default) approved."""
    from tests.test_partners_api import complete

    partner = await create(api, name=f"Partner {n}", n=n)
    await ok(
        await call(api, "PATCH", f"/partners/{partner['id']}", json={"version": 1, **complete(n)})
    )
    await ok(
        await call(
            api,
            "PUT",
            f"/partners/{partner['id']}/projects",
            json={"projects": [{"project_id": p} for p in projects]},
        )
    )
    if approve:
        await ok(
            await call(
                api, "POST", f"/partners/{partner['id']}/actions", json={"action": "approve"}
            )
        )
    await link(api, partner["id"], who)
    return partner


def test_a_partner_is_told_where_a_lead_stands_not_the_internal_stage() -> None:
    from app.modules.partners.portal_service import stage_of

    assert stage_of("Not Contacted", 0, False) == "Submitted"
    assert stage_of("Interested", 0, False) == "Submitted"
    assert stage_of("Interested", 2, False) == "Visited"
    assert stage_of("Lost", 1, False) == "Rejected"
    assert stage_of("Junk/Invalid", 0, False) == "Rejected"
    assert stage_of("Lost", 1, True) == "Booked"


async def test_a_partner_registers_a_lead_in_their_own_project_and_it_is_credited_to_them(
    api: AsyncClient,
) -> None:
    from tests.test_partners_api import project

    cedar, oak = await project(api, "cedar"), await project(api, "oak")
    await _ready(api, CP1, 1, cedar)
    asha = {"project_id": cedar, "name": "Asha Menon", "phone": "+919812345678", "note": "Expo"}

    made = await call(api, "POST", "/partner-portal/leads", CP1, json=asha)
    assert made.status_code == 201, made.text
    assert made.json()["lead_number"].startswith("LD-")

    leads = await ok(await call(api, "GET", "/partner-portal/leads", CP1))
    assert leads["total"] == 1
    row = leads["items"][0]
    assert (row["name"], row["stage"], row["phone_masked"]) == (
        "Asha Menon",
        "Submitted",
        "••••••5678",
    )
    assert "status" not in row  # the company's own stage is not shown
    assert (await ok(await call(api, "GET", "/partner-portal/summary", CP1)))["leads"] == 1

    # The same customer again is refused, and says nothing about the lead that already exists.
    again = await call(api, "POST", "/partner-portal/leads", CP1, json=asha)
    assert again.status_code == 409
    assert "Asha" not in again.text and "LD-" not in again.text
    assert (await ok(await call(api, "GET", "/partner-portal/leads", CP1)))["total"] == 1

    # A project they are not empanelled for, a field that names the partner, and a bad phone.
    assert (
        await call(api, "POST", "/partner-portal/leads", CP1, json={**asha, "project_id": oak})
    ).status_code == 422
    assert (
        await call(
            api,
            "POST",
            "/partner-portal/leads",
            CP1,
            json={**asha, "partner_id": str(uuid.uuid4())},
        )
    ).status_code == 422
    assert (
        await call(api, "POST", "/partner-portal/leads", CP1, json={**asha, "phone": "12345678"})
    ).status_code == 422
    # Someone who is not linked to a partner cannot register anything.
    other = {**asha, "phone": "+919812340000"}
    assert (await call(api, "POST", "/partner-portal/leads", CP2, json=other)).status_code == 403
    assert (await call(api, "POST", "/partner-portal/leads", VIEWER, json=other)).status_code == 403
    entries = {
        e["action"]
        for e in (await ok(await call(api, "GET", "/admin/audit-log?category=Partners&limit=100")))[
            "items"
        ]
    }
    assert "Partner registered a lead" in entries


async def test_a_partner_who_is_not_active_cannot_register_leads(api: AsyncClient) -> None:
    from tests.test_partners_api import project

    cedar = await project(api, "cedar")
    await _ready(api, CP1, 1, cedar, approve=False)  # still pending
    pending = await call(
        api,
        "POST",
        "/partner-portal/leads",
        CP1,
        json={"project_id": cedar, "name": "Asha", "phone": "+919812345678"},
    )
    assert pending.status_code == 403


async def test_a_partner_sees_their_projects_with_the_units_open_to_book(
    api: AsyncClient,
) -> None:
    inventory._TOKENS.clear()
    site = await inventory.build_site(api)
    await _ready(api, CP1, 1, site.project)
    shown = await ok(await call(api, "GET", "/partner-portal/projects", CP1))
    assert [p["project_id"] for p in shown] == [site.project]
    only = shown[0]
    assert {t["unit_type"] for t in only["unit_types"]} <= {"2 BHK", "3 BHK", "Other"}
    assert only["released"] >= only["available"] >= 0
    assert only["available"] == sum(t["available"] for t in only["unit_types"])
    assert set(only) == {"project_id", "project_name", "available", "released", "unit_types"}
    # Another partner's login, empanelled nowhere, sees no projects.
    await _ready(api, CP2, 2)
    assert await ok(await call(api, "GET", "/partner-portal/projects", CP2)) == []


async def test_a_partner_downloads_their_own_statement_and_staff_notice_goes_to_them(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    inventory._TOKENS.clear()
    site = await inventory.build_site(api)
    ravi = await _ready(api, CP1, 1, site.project)
    sita = await _ready(api, CP2, 2, site.project)
    ids: dict[str, str] = {}
    async with inventory.tamper(session, app_role):
        org = str(
            await session.scalar(
                text("select organization_id::text from projects where id = :p"),
                {"p": site.project},
            )
        )
        for key, partner, net in (
            ("ravi", ravi["id"], "12345.00"),
            ("sita", sita["id"], "77777.00"),
        ):
            ids[key] = str(
                await session.scalar(
                    text(
                        "insert into partner_commissions (id, organization_id, project_id, "
                        "partner_id, gross_amount, net_payable, status) values "
                        "(gen_random_uuid(), :o, :p, :partner, :net, :net, 'accrued') "
                        "returning id::text"
                    ),
                    {"o": org, "p": site.project, "partner": partner, "net": net},
                )
            )

    sheet = await call(api, "GET", "/partner-portal/commissions/export", CP1)
    assert sheet.status_code == 200
    assert sheet.headers["content-type"].startswith("text/csv")
    lines = sheet.text.strip().splitlines()
    assert lines[0].startswith("Date,Project,Booking")
    assert len(lines) == 2 and "12345.00" in lines[1] and "77777" not in sheet.text
    assert (await call(api, "GET", "/partner-portal/commissions/export", VIEWER)).status_code == 403

    # When staff approve and pay the commission, the partner's own login is told, and only theirs.
    await ok(await call(api, "POST", f"/partners/commissions/{ids['ravi']}/approve"))
    await ok(await call(api, "POST", f"/partners/commissions/{ids['ravi']}/pay"))
    mine = await ok(await call(api, "GET", "/notifications", CP1))
    assert {n["title"] for n in mine["items"]} == {"Commission approved", "Commission paid"}
    assert not (await ok(await call(api, "GET", "/notifications", CP2)))["items"]
    actions = {
        e["action"]
        for e in (await ok(await call(api, "GET", "/admin/audit-log?category=Partners&limit=100")))[
            "items"
        ]
    }
    assert "Partner downloaded a commission statement" in actions


# --- inviting a partner to the portal -----------------------------------------------------------


def _outbox(api: AsyncClient) -> Outbox:
    """Keep the invitation emails instead of sending them, so the test can open the link."""
    outbox = Outbox()
    api._transport.app.state.email_sender = outbox  # type: ignore[attr-defined]
    return outbox


async def _invite(
    api: AsyncClient, partner: str, email: str, who: str = ADMIN, **extra: Any
) -> Any:
    body = {
        "email": email,
        "name": "Ravi Kumar",
        "target_type": "module",
        "target_module_id": "crm",
        "partner_id": partner,
        **extra,
    }
    return await call(api, "POST", "/admin/invitations", who, json=body)


async def test_inviting_a_partner_links_their_new_login_when_they_accept(
    api: AsyncClient,
) -> None:
    from tests.test_partners_api import PW, audit, complete, project

    cedar = await project(api, "cedar")
    ravi = await create(api, n=1, email="ravi@partner.test")
    await ok(await call(api, "PATCH", f"/partners/{ravi['id']}", json={"version": 1, **complete()}))
    await ok(
        await call(
            api,
            "PUT",
            f"/partners/{ravi['id']}/projects",
            json={"projects": [{"project_id": cedar}]},
        )
    )
    await ok(await call(api, "POST", f"/partners/{ravi['id']}/actions", json={"action": "approve"}))

    outbox = _outbox(api)
    sent = await _invite(api, ravi["id"], "ravi@partner.test")
    assert sent.status_code == 201, sent.text
    shown = await ok(await call(api, "GET", f"/partners/{ravi['id']}"))
    assert shown["portal_user"] is None
    assert shown["portal_invitation"]["email"] == "ravi@partner.test"
    # Inviting again replaces the link in the first email: only the newest one works.
    assert (await _invite(api, ravi["id"], "ravi@partner.test")).status_code == 201
    mails = [i for i, mail in enumerate(outbox.sent) if mail.to == "ravi@partner.test"]
    assert len(mails) == 2
    # The email is written for a partner: what they get, the link, and where to sign in later.
    letter = outbox.sent[mails[1]]
    assert "partner portal" in letter.subject
    assert "/accept-invite#token=" in letter.text and "/sign-in" in letter.text
    assert "Channel Partner in CRM" not in letter.text
    stale = await call(
        api, "POST", "/auth/accept-invite", None,
        json={"token": outbox.token(mails[0]), "password": PW, "name": "Ravi Kumar"},
    )  # fmt: skip
    assert stale.status_code in (400, 401, 404, 410, 422)
    accepted = await call(
        api, "POST", "/auth/accept-invite", None,
        json={"token": outbox.token(mails[1]), "password": PW, "name": "Ravi Kumar"},
    )  # fmt: skip
    assert accepted.status_code == 200, accepted.text

    # The new login is linked to the partner with no second step.
    linked = await ok(await call(api, "GET", f"/partners/{ravi['id']}"))
    assert linked["portal_user"]["name"] == "Ravi Kumar" and linked["portal_invitation"] is None
    me = await ok(await call(api, "GET", "/auth/me", "ravi@partner.test"))
    assert me["modules"] == ["crm"]  # CRM only: no HRMS, and no employee record
    assert me["module_roles"] == {"crm": "Channel Partner"}
    assert me["module_permissions"]["crm"] == ["partners:portal"]
    assert me["permissions"] == []  # no organization permission either
    portal = await ok(await call(api, "GET", "/partner-portal/me", "ravi@partner.test"))
    assert portal["id"] == ravi["id"]
    entries = {e["action"] for e in await audit(api)}
    assert "Linked partner portal login" in entries


async def test_who_may_invite_a_partner_and_what_is_refused(api: AsyncClient) -> None:
    ravi = await create(api, n=1, email="ravi@partner.test")
    # Anyone who manages partners may, even without the Users permission; nobody else.
    assert (await _invite(api, ravi["id"], "a@partner.test", PM)).status_code == 201
    for who in (VIEWER, CP1):
        assert (await _invite(api, ravi["id"], "b@partner.test", who)).status_code == 403, who
    # A login that already exists is linked from the partner's page, not invited again.
    taken = await _invite(api, ravi["id"], CP2)
    assert taken.status_code == 409
    # Another organization's partner, an unknown one and a wrong kind of invitation.
    assert (await _invite(api, ravi["id"], "c@partner.test", BETA)).status_code == 404
    assert (await _invite(api, str(uuid.uuid4()), "c@partner.test")).status_code == 404
    assert (
        await _invite(api, ravi["id"], "c@partner.test", target_module_id="hrms")
    ).status_code == 422
    assert (
        await _invite(api, ravi["id"], "c@partner.test", target_type="organization")
    ).status_code == 422
    # Terminated partners cannot be given a login.
    await ok(
        await call(
            api,
            "POST",
            f"/partners/{ravi['id']}/actions",
            json={"action": "terminate", "reason": "x"},
        )
    )
    assert (await _invite(api, ravi["id"], "d@partner.test")).status_code == 404


async def test_an_organization_without_the_channel_partner_role_gets_it_on_the_first_invite(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ravi = await create(api, n=1, email="ravi@partner.test")
    async with inventory.tamper(session, app_role):
        await session.execute(
            text(
                "update module_roles set name = 'Old partner role' "
                "where module_id = 'crm' and name = 'Channel Partner'"
            )
        )
    sent = await _invite(api, ravi["id"], "ravi@partner.test")
    assert sent.status_code == 201, sent.text
    roles = await ok(await call(api, "GET", "/admin/module-roles?module_id=crm", ADMIN))
    made = [r for r in roles if r["name"] == "Channel Partner"]
    assert len(made) == 1
    assert made[0]["permissions"] == ["partners:portal"]
