"""Tells Postgres which organization a session acts for, so row level security can enforce it.

The database policies (migration 0003) compare each tenant row with ``app.org_id``. That setting is
transaction-local, and a service commits in the middle of a request, so the value is remembered on
the session and re-applied whenever the session begins a new transaction.

Bindings:
- ``bind_tenant``: the organization of an authenticated request.
- ``bind_login_email``: lets an anonymous login read exactly the one user row it is signing in.
"""

import uuid

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

_ORG = "app.org_id"
_LOGIN_EMAIL = "app.login_email"
_ACCOUNT = "app.account_id"
_INVITE_HASH = "app.invite_hash"
_INTAKE_HASH = "app.intake_hash"
_FORM_TOKEN = "app.form_token"  # noqa: S105
_DEVICE_HASH = "app.device_hash"
_POSITION_TOKEN = "app.position_token"  # noqa: S105
_SET = text("SELECT set_config(:name, :value, true)")  # true: local to the transaction


@event.listens_for(Session, "after_begin")
def _reapply(session: Session, _transaction: SessionTransaction, connection: Connection) -> None:
    for name, key in (
        (_ORG, "tenant_org"),
        (_LOGIN_EMAIL, "login_email"),
        (_ACCOUNT, "account_id"),
        (_INVITE_HASH, "invite_hash"),
        (_INTAKE_HASH, "intake_hash"),
        (_FORM_TOKEN, "form_token"),
        (_DEVICE_HASH, "device_hash"),
        (_POSITION_TOKEN, "position_token"),
    ):
        value = session.info.get(key)
        if value:
            connection.execute(_SET, {"name": name, "value": value})


async def bind_tenant(session: AsyncSession, organization_id: uuid.UUID) -> None:
    session.sync_session.info["tenant_org"] = str(organization_id)
    await session.execute(_SET, {"name": _ORG, "value": str(organization_id)})


async def bind_login_email(session: AsyncSession, email: str) -> None:
    session.sync_session.info["login_email"] = email
    await session.execute(_SET, {"name": _LOGIN_EMAIL, "value": email})


async def bind_account(session: AsyncSession, account_id: uuid.UUID) -> None:
    session.sync_session.info["account_id"] = str(account_id)
    await session.execute(_SET, {"name": _ACCOUNT, "value": str(account_id)})


async def bind_invite_hash(session: AsyncSession, token_hash: str) -> None:
    session.sync_session.info["invite_hash"] = token_hash
    await session.execute(_SET, {"name": _INVITE_HASH, "value": token_hash})


async def bind_intake_hash(session: AsyncSession, key_hash: str) -> None:
    """Lets the public intake endpoint read exactly the one intake key whose hash it was sent."""
    session.sync_session.info["intake_hash"] = key_hash
    await session.execute(_SET, {"name": _INTAKE_HASH, "value": key_hash})


async def bind_form_token(session: AsyncSession, token: str) -> None:
    """Lets the public capture form endpoint read exactly the form matching its token."""
    session.sync_session.info["form_token"] = token
    await session.execute(_SET, {"name": _FORM_TOKEN, "value": token})


async def bind_device_hash(session: AsyncSession, key_hash: str) -> None:
    """Lets a biometric device read exactly the one device row whose key hash it sent."""
    session.sync_session.info["device_hash"] = key_hash
    await session.execute(_SET, {"name": _DEVICE_HASH, "value": key_hash})


async def bind_position_token(session: AsyncSession, token: str) -> None:
    """Lets the public job-apply endpoint read exactly the position matching its share_token."""
    session.sync_session.info["position_token"] = token
    await session.execute(_SET, {"name": _POSITION_TOKEN, "value": token})


async def clear_bindings(session: AsyncSession) -> None:
    for key in (
        "tenant_org",
        "login_email",
        "account_id",
        "invite_hash",
        "intake_hash",
        "form_token",
        "device_hash",
        "position_token",
    ):
        session.sync_session.info.pop(key, None)
    for name in (
        _ORG,
        _LOGIN_EMAIL,
        _ACCOUNT,
        _INVITE_HASH,
        _INTAKE_HASH,
        _FORM_TOKEN,
        _DEVICE_HASH,
        _POSITION_TOKEN,
    ):
        await session.execute(_SET, {"name": name, "value": ""})
