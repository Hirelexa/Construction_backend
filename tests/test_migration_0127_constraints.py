# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""What migration 0127 added to the legacy reconciliation, checked at the database: the new match kind,
its one target, the side and amount rules in the check function, duplicate protection, organization
isolation and the row security policy. The earlier kinds keep working exactly as before."""

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.test_fpna_financing_recon import bank_line
from tests.test_fpna_treasury_api import TODAY

MATCH = (
    "insert into reconciliation_matches (organization_id, bank_line_id, kind, financing_id, status,"
    " decided_at) values (:o, :l, 'financing', :f, 'confirmed', now())"
)
PAYMENT_MATCH = (
    "insert into reconciliation_matches (organization_id, bank_line_id, kind, payment_id, status,"
    " decided_at) values (:o, :l, 'payment', :p, 'confirmed', now())"
)
ENTRY = (
    "insert into bank_financing_entries (id, organization_id, project_id, bank_account_id, kind, amount,"
    " principal, interest, fees, entry_date, source_type, source_id) values (:i, :o, :p, :a, :k, :m, :m,"
    " 0, 0, :d, 'test', :s)"
)


async def refused(session: AsyncSession, app_role: AppRole, statement: str, **params: Any) -> bool:
    """True when the database refuses the statement. A savepoint keeps the test's transaction usable."""
    async with inv.tamper(session, app_role):
        try:
            async with session.begin_nested():
                await session.execute(text(statement), params)
        except DBAPIError:
            return True
    return False


async def entry(
    session: AsyncSession, app_role: AppRole, ids: dict[str, Any], kind: str, amount: str
) -> uuid.UUID:
    fin = ids["fin"]
    eid = uuid.uuid4()
    await fp.sql(
        session, app_role, ENTRY,
        i=eid, o=fin.org, p=fin.project, a=ids["account"], k=kind, m=amount, d=TODAY, s=uuid.uuid4(),
    )  # fmt: skip
    return eid


async def test_the_check_function_enforces_side_amount_and_account(
    api: Any, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    org = ids["fin"].org
    draw = await entry(session, app_role, ids, "drawdown", "1000.00")
    credit = await bank_line(session, app_role, ids, "0", "1000.00")
    debit = await bank_line(session, app_role, ids, "1000.00", "0")
    short = await bank_line(session, app_role, ids, "0", "999.00")
    for line in (debit, short):  # a drawdown is money in, and the whole amount
        assert await refused(session, app_role, MATCH, o=org, l=line, f=draw)
    assert not await refused(session, app_role, MATCH, o=org, l=credit, f=draw)
    repay = await entry(session, app_role, ids, "repayment", "1000.00")
    money_in = await bank_line(session, app_role, ids, "0", "1000.00")
    assert await refused(session, app_role, MATCH, o=org, l=money_in, f=repay)  # money out only
    assert not await refused(session, app_role, MATCH, o=org, l=debit, f=repay)


async def test_one_entry_one_line_and_the_old_kinds_are_untouched(
    api: Any, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin, org = ids["fin"], ids["fin"].org
    draw = await entry(session, app_role, ids, "drawdown", "500.00")
    one = await bank_line(session, app_role, ids, "0", "500.00")
    two = await bank_line(session, app_role, ids, "0", "500.00")
    assert not await refused(session, app_role, MATCH, o=org, l=one, f=draw)
    assert await refused(session, app_role, MATCH, o=org, l=two, f=draw)  # an entry clears one line
    other = await entry(session, app_role, ids, "drawdown", "500.00")
    assert await refused(session, app_role, MATCH, o=org, l=one, f=other)  # a line takes one entry
    # a payment still matches exactly as before, and a wrong amount is still refused
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    paid = await fs.pay(api, fin, booking, "700.00", bank_account_id=ids["account"])
    right = await bank_line(session, app_role, ids, "0", "700.00")
    wrong = await bank_line(session, app_role, ids, "0", "701.00")
    assert await refused(session, app_role, PAYMENT_MATCH, o=org, l=wrong, p=paid["id"])
    assert not await refused(session, app_role, PAYMENT_MATCH, o=org, l=right, p=paid["id"])


async def test_the_new_kind_has_exactly_one_target_and_stays_in_its_organization(
    api: Any, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    org = ids["fin"].org
    line = await bank_line(session, app_role, ids, "0", "100.00")
    draw = await entry(session, app_role, ids, "drawdown", "100.00")
    none = (
        "insert into reconciliation_matches (organization_id, bank_line_id, kind, status, decided_at)"
        " values (:o, :l, 'financing', 'confirmed', now())"
    )
    assert await refused(session, app_role, none, o=org, l=line)  # kind financing, no target
    mixed = (
        "insert into reconciliation_matches (organization_id, bank_line_id, kind, financing_id, status,"
        " decided_at) values (:o, :l, 'payment', :f, 'confirmed', now())"
    )
    assert await refused(
        session, app_role, mixed, o=org, l=line, f=draw
    )  # a target of another kind
    assert await refused(session, app_role, MATCH, o=str(uuid.uuid4()), l=line, f=draw)  # other org


async def test_the_new_table_has_row_security_period_lock_and_a_guarded_amount(
    api: Any, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    async with inv.tamper(session, app_role):
        forced = await session.scalar(
            text(
                "select relforcerowsecurity and relrowsecurity from pg_class"
                " where relname = 'bank_financing_entries'"
            )
        )
        policy = await session.scalar(
            text("select count(*) from pg_policies where tablename = 'bank_financing_entries'")
        )
        lock = await session.scalar(
            text(
                "select count(*) from pg_trigger where tgname = 'bank_financing_entries_fpna_lock'"
            )
        )
    assert forced is True
    assert policy == 1
    assert lock == 1
    fin = ids["fin"]
    base = {
        "i": uuid.uuid4(),
        "o": fin.org,
        "p": fin.project,
        "a": ids["account"],
        "d": TODAY,
        "s": uuid.uuid4(),
    }
    assert await refused(session, app_role, ENTRY, k="drawdown", m="0.00", **base)
    assert await refused(session, app_role, ENTRY, k="interest", m="10.00", **base)
