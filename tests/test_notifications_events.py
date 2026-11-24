# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""The events that tell people things, the reminder command and the retention purge.

Each API test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.modules.auth.interface import active_user_ids_with_permission
from app.modules.notifications.interface import format_rupees, notify, notify_users_with_permission
from app.modules.notifications.maintenance import purge_old_notifications
from tests.conftest import AppRole
from tests.finance_support import (  # noqa: F401  (fixtures: accounts, api, world)
    ACCOUNTS,
    ACCOUNTS2,
    accounts,
    api,
    backdate_invoice,
    booking,
    build,
    pay,
    raise_invoice,
    world,
)
from tests.test_flows_api import Outbox
from tests.test_inventory_api import ADMIN, BETA, PM, SALES, SALES2, VIEWER, call, move, ok, tamper
from tests.test_sales_api import booked, lead, source  # noqa: F401  (fixture: source)
from tests.test_sales_api import site as sales_site  # noqa: F401  (fixture)

STRONG = "correct horse battery staple"


async def user_id(session: AsyncSession, app_role: AppRole, email: str) -> str:
    async with tamper(session, app_role):
        return str(
            await session.scalar(text("select id::text from users where email = :e"), {"e": email})
        )


async def notes(
    session: AsyncSession, app_role: AppRole, who: str, kind: str | None = None
) -> list[dict[str, Any]]:
    """What ``who`` was told (oldest first), optionally of one kind."""
    async with tamper(session, app_role):
        found = await session.execute(
            text(
                "select n.kind, n.title, n.body, n.link, n.project_id::text as project_id, "
                "n.dedupe_key from notifications n join users u on u.id = n.user_id "
                "where u.email = :e and (cast(:k as text) is null or n.kind = :k) "
                "order by n.created_at, n.id"
            ),
            {"e": who, "k": kind},
        )
        return [dict(r._mapping) for r in found.all()]


async def everyone_told(session: AsyncSession, app_role: AppRole, kind: str) -> set[str]:
    async with tamper(session, app_role):
        found = await session.scalars(
            text(
                "select u.email from notifications n join users u on u.id = n.user_id "
                "where n.kind = :k"
            ),
            {"k": kind},
        )
        return {str(e) for e in found.all()}


# --- a lead is assigned -----------------------------------------------------------------------


async def test_a_lead_created_with_an_owner_tells_the_owner(
    api: AsyncClient, sales_site: Any, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    owner = await user_id(session, app_role, SALES)
    await lead(api, sales_site, source, owner_id=owner)
    told = await notes(session, app_role, SALES, "lead_assigned")
    assert told == [
        {
            "kind": "lead_assigned",
            "title": "A lead was assigned to you",
            "body": "Asha Rao",
            "link": "/sales/leads",
            "project_id": sales_site.project,
            "dedupe_key": None,
        }
    ]
    assert await notes(session, app_role, ADMIN) == []  # the person who did it is not told
    assert await notes(session, app_role, PM) == []


async def test_creating_a_lead_for_yourself_tells_nobody(
    api: AsyncClient, sales_site: Any, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    await lead(api, sales_site, source, owner_id=await user_id(session, app_role, ADMIN))
    assert await everyone_told(session, app_role, "lead_assigned") == set()


async def test_assigning_leads_in_bulk_tells_the_new_owner_once_per_lead(
    api: AsyncClient, sales_site: Any, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    ids = [
        await lead(api, sales_site, source, f"+91987650000{n}", first_name=f"Lead{n}")
        for n in range(3)
    ]
    owner = await user_id(session, app_role, SALES)

    async def assign(who: str, to: str, picked: list[str]) -> dict[str, Any]:
        response = await call(
            api, "POST", sales_site.path("/leads/actions"), who,
            json={"action": "assign", "owner_id": to, "lead_ids": picked},
        )  # fmt: skip
        return dict(await ok(response))

    assert (await assign(PM, owner, ids[:2]))["changed"] == 2
    told = await notes(session, app_role, SALES, "lead_assigned")
    assert sorted(t["body"] for t in told) == ["Lead0 Rao", "Lead1 Rao"]
    assert {t["link"] for t in told} == {"/sales/leads"}
    assert {t["project_id"] for t in told} == {sales_site.project}

    # The same leads again change nothing, so nothing new is written.
    assert (await assign(PM, owner, ids[:2]))["changed"] == 0
    assert len(await notes(session, app_role, SALES, "lead_assigned")) == 2

    # Assigning to yourself writes nothing for you.
    mine = await user_id(session, app_role, PM)
    assert (await assign(PM, mine, ids[2:]))["changed"] == 1
    assert await notes(session, app_role, PM, "lead_assigned") == []


# --- a booking is created -----------------------------------------------------------------------


async def test_booking_a_lead_tells_its_owner_but_not_the_person_who_booked(
    api: AsyncClient, sales_site: Any, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    owner = await user_id(session, app_role, SALES)
    lead_id = await lead(api, sales_site, source, owner_id=owner)
    created = await booked(api, sales_site, lead_id, "A-0101", who=PM)
    told = await notes(session, app_role, SALES, "booking_created")
    assert len(told) == 1
    assert told[0]["title"] == "Booking created"
    assert told[0]["link"] == "/sales/bookings"
    assert told[0]["project_id"] == sales_site.project
    assert "A-0101" in told[0]["body"]
    assert "Asha Rao" in told[0]["body"]
    assert told[0]["dedupe_key"] == f"booking:{created['id']}"
    assert await notes(session, app_role, PM, "booking_created") == []
    assert await notes(session, app_role, ADMIN, "booking_created") == []


async def test_booking_your_own_lead_or_a_lead_with_no_owner_tells_nobody(
    api: AsyncClient, sales_site: Any, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    own = await lead(
        api, sales_site, source, "+919876500001", owner_id=await user_id(session, app_role, SALES)
    )
    await booked(api, sales_site, own, "A-0101", who=SALES)
    nobody = await lead(api, sales_site, source, "+919876500002")
    await booked(api, sales_site, nobody, "A-0102", who=PM)
    assert await everyone_told(session, app_role, "booking_created") == set()


# --- a payment is received ----------------------------------------------------------------------


async def test_a_payment_tells_the_finance_viewers_but_not_the_person_who_recorded_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    bid = await booking(session, app_role, fin)
    payment = await pay(api, fin, bid, "100000.00", who=ACCOUNTS)

    # Administrator (holds everything), Project manager, Viewer and the other accountant hold
    # finance:view; the Sales executive does not; the recorder is not told about their own entry.
    assert await everyone_told(session, app_role, "payment_received") == {
        ADMIN,
        PM,
        VIEWER,
        ACCOUNTS2,
    }
    told = (await notes(session, app_role, PM, "payment_received"))[0]
    assert told["title"] == "Payment received"
    assert told["link"] == "/finance/invoices"
    assert told["project_id"] == fin.project
    assert told["body"] == f"₹1,00,000.00 from Walk In Buyer (receipt {payment['receipt_number']})"
    assert told["dedupe_key"] == f"payment:{payment['id']}"
    assert await notes(session, app_role, SALES) == []
    assert await notes(session, app_role, BETA) == []


async def test_repeating_a_payment_request_does_not_tell_anyone_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    bid = await booking(session, app_role, fin)
    key = uuid.uuid4().hex
    ref = "UTR-REPLAY-0001"
    await pay(api, fin, bid, "50000.00", who=ACCOUNTS, key=key, reference=ref)
    # The same request again is answered from the first one (200), not recorded twice.
    await pay(api, fin, bid, "50000.00", who=ACCOUNTS, key=key, reference=ref, expect=200)
    assert len(await notes(session, app_role, ADMIN, "payment_received")) == 1


# --- an invitation is accepted ------------------------------------------------------------------


async def invite(api: AsyncClient) -> Outbox:
    """ADMIN invites Nia as a Viewer; the returned outbox holds the email with the link."""
    app = api._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    outbox = Outbox()
    app.state.email_sender = outbox
    roles = (await call(api, "GET", "/admin/roles", ADMIN)).json()
    viewer = next(r["id"] for r in roles if r["name"] == "Viewer")
    invited = await call(
        api, "POST", "/admin/invitations", ADMIN,
        json={"email": "nia@acme.test", "role_id": viewer, "name": "Nia New"},
    )  # fmt: skip
    assert invited.status_code == 201, invited.text
    return outbox


async def accept(api: AsyncClient, outbox: Outbox) -> Any:
    api.cookies.clear()
    return await api.post(
        "/api/v1/auth/accept-invite", json={"token": outbox.token(), "password": STRONG}
    )


async def test_accepting_an_invitation_tells_the_person_who_sent_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    joined = await accept(api, await invite(api))
    assert joined.status_code == 200, joined.text
    told = await notes(session, app_role, ADMIN, "invitation_accepted")
    assert len(told) == 1
    assert (told[0]["title"], told[0]["body"], told[0]["link"]) == (
        "Nia New joined",
        "nia@acme.test",
        "/admin/users",
    )
    assert told[0]["project_id"] is None
    assert told[0]["dedupe_key"] == f"invitation-accepted:{joined.json()['user']['id']}"
    assert await notes(session, app_role, "nia@acme.test") == []  # not the one who joined
    assert await everyone_told(session, app_role, "invitation_accepted") == {ADMIN}


async def test_an_inviter_who_is_no_longer_active_is_not_told(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    outbox = await invite(api)
    async with tamper(session, app_role):  # suspended after the invitation went out
        await session.execute(
            text("update users set status = 'suspended' where email = :e"), {"e": ADMIN}
        )
    joined = await accept(api, outbox)
    assert joined.status_code == 200, joined.text
    assert await everyone_told(session, app_role, "invitation_accepted") == set()


# --- notify itself ------------------------------------------------------------------------------


@pytest.fixture
async def acme(world: None, accounts: None, session: AsyncSession) -> uuid.UUID:
    return uuid.UUID(
        str(await session.scalar(text("select id from organizations where name = 'Acme Builders'")))
    )


async def uid(session: AsyncSession, email: str) -> uuid.UUID:
    return uuid.UUID(
        str(await session.scalar(text("select id from users where email = :e"), {"e": email}))
    )


async def count(session: AsyncSession, **where: Any) -> int:
    clause = " and ".join(f"{k} = :{k}" for k in where) or "true"
    return int(
        await session.scalar(text(f"select count(*) from notifications where {clause}"), where)  # noqa: S608
        or 0
    )


async def test_notify_writes_a_row_and_a_repeated_key_writes_nothing(
    session: AsyncSession, acme: uuid.UUID
) -> None:
    sales = await uid(session, SALES)
    fields: dict[str, Any] = {
        "organization_id": acme,
        "user_id": sales,
        "kind": "demo",
        "title": "Hello",
        "link": "/inventory",
        "dedupe_key": "demo:1",
    }
    assert await notify(session, **fields) is True
    assert await notify(session, **fields) is False
    assert await count(session, user_id=sales) == 1
    # The key is per person, and a changed key is a new event.
    assert await notify(session, **{**fields, "user_id": await uid(session, SALES2)}) is True
    assert await notify(session, **{**fields, "dedupe_key": "demo:2"}) is True
    # No key: never blocked.
    for _ in range(2):
        assert await notify(session, **{**fields, "dedupe_key": None}) is True
    assert await count(session, user_id=sales) == 4


async def test_notify_never_tells_the_person_who_caused_the_event(
    session: AsyncSession, acme: uuid.UUID
) -> None:
    sales, admin = await uid(session, SALES), await uid(session, ADMIN)
    base: dict[str, Any] = {"organization_id": acme, "kind": "demo", "title": "Hi"}
    assert await notify(session, user_id=sales, actor_id=sales, **base) is False
    assert await notify(session, user_id=sales, actor_id=admin, **base) is True
    assert await notify(session, user_id=sales, actor_id=None, **base) is True
    assert await count(session) == 2


async def test_notify_clips_long_text_and_refuses_a_link_that_leaves_the_app(
    session: AsyncSession, acme: uuid.UUID
) -> None:
    sales = await uid(session, SALES)
    base: dict[str, Any] = {"organization_id": acme, "user_id": sales, "kind": "demo"}
    assert await notify(session, title="t" * 500, body="b" * 900, **base) is True
    row = (await session.execute(text("select title, body from notifications"))).one()
    assert (len(row.title), len(row.body)) == (160, 300)
    assert row.title.endswith("…")
    assert row.body.endswith("…")
    for bad in ("https://evil.test", "//evil.test", "sales/leads"):
        with pytest.raises(ValueError, match="in-app path"):
            await notify(session, title="x", link=bad, **base)
    with pytest.raises(ValueError, match="dedupe key"):
        await notify(session, title="x", dedupe_key="k" * 121, **base)


async def test_notify_users_with_permission_tells_active_holders_only(
    session: AsyncSession, acme: uuid.UUID
) -> None:
    await session.execute(
        text("update users set status = 'suspended' where email = :e"), {"e": ACCOUNTS2}
    )
    told = await notify_users_with_permission(
        session,
        organization_id=acme,
        permission="finance:view",
        kind="demo",
        title="Money",
        actor_id=await uid(session, ADMIN),
    )
    rows = (
        await session.execute(
            text("select u.email from notifications n join users u on u.id = n.user_id")
        )
    ).all()
    emails = {r.email for r in rows}
    # PM, Accounts and Viewer hold finance:view; the actor, the suspended accountant, the Sales
    # executives (no finance:view) and the other organization are not told.
    assert emails == {PM, ACCOUNTS, VIEWER}
    assert told == 3


async def test_who_holds_a_permission_includes_the_administrator_and_checks_the_key(
    session: AsyncSession, acme: uuid.UUID
) -> None:
    holders = set(await active_user_ids_with_permission(session, acme, "sales:book"))
    assert holders == {await uid(session, e) for e in (ADMIN, PM, SALES, SALES2)}
    with pytest.raises(ValueError, match="unknown permission"):
        await active_user_ids_with_permission(session, acme, "finance:everything")
    with pytest.raises(ValueError, match="unknown permission"):
        await notify_users_with_permission(
            session, organization_id=acme, permission="nope:nope", kind="demo", title="x"
        )


@pytest.mark.parametrize(
    ("amount", "shown"),
    [
        ("0", "₹0.00"),
        ("5", "₹5.00"),
        ("999.5", "₹999.50"),
        ("1000", "₹1,000.00"),
        ("100000", "₹1,00,000.00"),
        ("1250000.505", "₹12,50,000.50"),
        ("12345678.9", "₹1,23,45,678.90"),
        ("-2500", "-₹2,500.00"),
    ],
)
def test_money_is_shown_in_rupees_with_indian_grouping(amount: str, shown: str) -> None:
    assert format_rupees(Decimal(amount)) == shown


# --- the reminder command -----------------------------------------------------------------------


def test_the_notify_due_command_is_wired(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def done(_settings: Any) -> str:
        return "Created 0 follow_up_due."

    monkeypatch.setattr(cli, "notify_due", done)
    assert cli.main(["notify-due"]) == 0
    assert "Created 0 follow_up_due." in capsys.readouterr().out
    assert "notify-due" in (cli.__doc__ or "")


async def test_reminders_are_written_once_and_a_second_run_writes_nothing(
    api: AsyncClient,
    source: str,
    session: AsyncSession,
    app_role: AppRole,
) -> None:
    fin = await build(api, session, app_role)
    site = fin.site
    await move(api, site, "open", list(site.units))
    sales = await user_id(session, app_role, SALES)

    # Follow-ups: one due, one tomorrow, one due but nobody owns it, one long past.
    due = await lead(api, site, source, "+919876500011", owner_id=sales, first_name="Due")
    later = await lead(api, site, source, "+919876500012", owner_id=sales, first_name="Later")
    unowned = await lead(api, site, source, "+919876500013", first_name="Unowned")
    old = await lead(api, site, source, "+919876500014", owner_id=sales, first_name="Old")
    # Site visits: one in 3 hours (told), one in 30 hours, one with no host.
    soon = await ok(
        await call(
            api, "POST", site.path("/site-visits"), SALES,
            json={"lead_id": due, "host_id": sales,
                  "scheduled_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat()},
        ),
        201,
    )  # fmt: skip
    visit_ids = []
    for hours in (30, 3):
        made = await ok(
            await call(
                api, "POST", site.path("/site-visits"), SALES,
                json={"lead_id": later,
                      "scheduled_at": (datetime.now(UTC) + timedelta(hours=hours)).isoformat()},
            ),
            201,
        )  # fmt: skip
        visit_ids.append(made["id"])
    # Holds: one that ends in an hour (told), one in five hours.
    await ok(await move(api, site, "hold", ["A-0101", "A-0102"], SALES))
    # Invoices: one overdue, one not due yet.
    fin.n = 1000  # the helper numbers its own leads; stay clear of the ones made above
    bid = await booking(session, app_role, fin)
    overdue = await raise_invoice(api, fin, bid, "250000.00")
    await raise_invoice(api, fin, bid, "100000.00", days=30)

    async with tamper(session, app_role):
        await session.execute(  # a visit nobody hosts has nobody to remind
            text("update site_visits set host_id = null where id = :i"),
            {"i": uuid.UUID(visit_ids[1])},
        )
        for ident, when in (
            (due, "- interval '1 hour'"),
            (later, "+ interval '1 day'"),
            (unowned, "- interval '1 hour'"),
            (old, "- interval '30 days'"),
        ):
            await session.execute(
                text(f"update leads set next_follow_up_at = now() {when} where id = :i"),  # noqa: S608
                {"i": uuid.UUID(ident)},
            )
        for unit, when in (("A-0101", "1 hour"), ("A-0102", "5 hours")):
            await session.execute(
                text(
                    f"update unit_holds set expires_at = now() + interval '{when}' "  # noqa: S608
                    "where unit_id = :u and released_at is null"
                ),
                {"u": uuid.UUID(site.units[unit])},
            )

    await backdate_invoice(session, app_role, overdue["id"], 40)  # due 10 days ago

    async with tamper(session, app_role):
        first = await cli.notify_due_reminders(session)
    viewers = {ADMIN, PM, VIEWER, ACCOUNTS, ACCOUNTS2}
    assert first == {
        "follow_up_due": 1,
        "site_visit_soon": 1,
        "hold_expiring": 1,
        "invoice_overdue": len(viewers),
    }

    follow_up = await notes(session, app_role, SALES, "follow_up_due")
    assert len(follow_up) == 1
    assert follow_up[0]["title"] == "Follow-up due"
    assert follow_up[0]["body"] == "Due Rao"
    assert (follow_up[0]["link"], follow_up[0]["project_id"]) == ("/sales/leads", site.project)
    assert follow_up[0]["dedupe_key"].startswith(f"follow-up:{due}:")
    visit = await notes(session, app_role, SALES, "site_visit_soon")
    assert [(v["link"], v["dedupe_key"]) for v in visit] == [
        ("/sales/leads", f"visit:{soon['id']}")
    ]
    assert "Due Rao" in visit[0]["body"]
    hold = await notes(session, app_role, SALES, "hold_expiring")
    assert len(hold) == 1
    assert hold[0]["link"] == "/inventory"
    assert "A-0101" in hold[0]["body"]
    assert "A-0102" not in hold[0]["body"]
    assert hold[0]["dedupe_key"].startswith(f"hold:{site.units['A-0101']}:")
    assert await everyone_told(session, app_role, "invoice_overdue") == viewers
    late = (await notes(session, app_role, ACCOUNTS, "invoice_overdue"))[0]
    assert late["link"] == "/finance/invoices"
    assert late["project_id"] == fin.project
    assert late["dedupe_key"] == f"overdue:{overdue['id']}"
    assert "₹2,50,000.00" in late["body"]
    assert overdue["invoice_number"] in late["body"]

    async with tamper(session, app_role):
        total = await session.scalar(text("select count(*) from notifications"))
        again = await cli.notify_due_reminders(session)
        assert await session.scalar(text("select count(*) from notifications")) == total
    assert again == {kind: 0 for kind in first}


# --- retention ----------------------------------------------------------------------------------


async def test_notifications_older_than_ninety_days_are_purged(
    session: AsyncSession, acme: uuid.UUID
) -> None:
    sales = await uid(session, SALES)
    for title, days, extra in (
        ("old", 91, ""),
        ("old-cleared", 120, ", cleared_at = now()"),
        ("recent", 89, ""),
        ("today", 0, ""),
    ):
        ident = uuid.uuid4()
        await session.execute(
            text(
                "insert into notifications (id, organization_id, user_id, kind, title) "
                "values (:i, :o, :u, 'demo', :t)"
            ),
            {"i": ident, "o": acme, "u": sales, "t": title},
        )
        await session.execute(
            text(
                f"update notifications set created_at = now() - make_interval(days => :d){extra} "  # noqa: S608
                "where id = :i"
            ),
            {"d": days, "i": ident},
        )
    assert await purge_old_notifications(session) == 2
    left = (await session.scalars(text("select title from notifications order by title"))).all()
    assert list(left) == ["recent", "today"]
    assert await purge_old_notifications(session) == 0
