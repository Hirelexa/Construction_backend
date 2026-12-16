"""Finance & collections automation: who may raise demand letters and payment reminder rules.

These endpoints once required ``finance:record``, a key no role can hold since it became
``finance:payments``, so every caller was refused. Each test runs as the superuser and as a plain
role, where row level security really applies.
"""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fx
from tests.conftest import AppRole
from tests.finance_support import ACCOUNTS, ADMIN, SALES, TODAY, VIEWER, booking, build, call, ok

world = fx.world
accounts = fx.accounts
api = fx.api


async def test_accounts_raise_review_and_send_a_demand_letter(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    booking_id = await booking(session, app_role, fin)
    body = {
        "booking_id": booking_id,
        "milestone_name": "Completion of 4th slab",
        "amount_due": "850000.00",
        "due_date": str(TODAY),
    }
    for who in (ADMIN, ACCOUNTS):
        letter = await ok(await call(api, "POST", fin.path("/demand-letters"), who, json=body), 201)
        assert letter["milestone_name"] == "Completion of 4th slab"
    await ok(await call(api, "POST", fin.path(f"/demand-letters/{letter['id']}/review"), ACCOUNTS))
    await ok(await call(api, "POST", fin.path(f"/demand-letters/{letter['id']}/send"), ACCOUNTS))
    listed = await ok(await call(api, "GET", fin.path("/demand-letters"), VIEWER))
    assert len(listed) == 2
    # Reading is not raising: a viewer or a salesperson cannot write a letter.
    for who in (VIEWER, SALES):
        refused = await call(api, "POST", fin.path("/demand-letters"), who, json=body)
        assert refused.status_code == 403, who


async def test_accounts_set_up_payment_reminder_rules(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    rule = {
        "name": "Gentle reminder",
        "stage": "t_minus_3",
        "offset_days": -3,
        "channel": "email",
        "template_body": "Dear {name}, your instalment is due on {due_date}.",
    }
    created = await ok(
        await call(api, "POST", fin.path("/payment-reminders/rules"), ACCOUNTS, json=rule), 201
    )
    assert created["name"] == "Gentle reminder"
    await ok(await call(api, "POST", fin.path("/payment-reminders/run"), ACCOUNTS))
    refused = await call(api, "POST", fin.path("/payment-reminders/rules"), VIEWER, json=rule)
    assert refused.status_code == 403
