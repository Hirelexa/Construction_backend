# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""What each domain registers with the shared layer, by document kind.

A domain calls ``register_kind`` (and, for lookups, ``register_options``) at import time from its
``service`` module; ``facade`` imports every domain service so the registry is complete before the
first request. The shared layer never imports a domain package directly.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.workflows.choices import SubjectType

if TYPE_CHECKING:
    from app.modules.procurement.common.caller import Rc5Caller
    from app.modules.procurement.contract import Rc5Option

# (session, organization_id, project_id, id) -> the ORM row locked FOR UPDATE, or None
Loader = Callable[[AsyncSession, uuid.UUID, uuid.UUID, uuid.UUID], Awaitable[Any]]
# (session, auth, client, row, outcome, comment): the domain effect of a final approval outcome, after
# the shared applier moved the row. outcome is "<purpose>:<result>": purpose approve | cancel |
# reversal, result approved | returned | rejected. Only "approve:*" changed the row's status.
OnOutcome = Callable[[AsyncSession, AuthContext, ClientInfo, Any, str, str | None], Awaitable[None]]
# (session, rc, search, parent_id, cursor, limit) -> (options, next_cursor)
OptionSource = Callable[
    [AsyncSession, "Rc5Caller", str | None, uuid.UUID | None, str | None, int],
    Awaitable[tuple[list["Rc5Option"], str | None]],
]


@dataclass(frozen=True)
class KindSpec:
    kind: str
    view_key: str  # the domain's read grant: generic lists and lookups use it like the detail read
    act_op: str  # the operation whose x-action-permissions filter the actions a reader is shown
    subject: SubjectType | None  # the approval engine's subject, or None for kinds never approved
    load: Loader
    # status -> the actions that state allows (before grants, maker-checker and assignment)
    transitions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    on_outcome: OnOutcome | None = None
    # actions that decide (the submitter may never take them)
    decisions: frozenset[str] = frozenset({"approve", "return", "reject", "verify"})


@dataclass(frozen=True)
class ResolvedPolicy:
    """The effective procurement policy and workflow for one submission (pinned on the approval)."""

    policy_id: uuid.UUID | None
    policy_version: int | None
    workflow_id: uuid.UUID
    band_floor: Decimal | None
    band_ceiling: Decimal | None


# (session, rc, kind, amount, department_id, on) -> the policy and workflow, or None: none applies
PolicyResolver = Callable[
    [AsyncSession, "Rc5Caller", str, Decimal | None, uuid.UUID | None, date],
    Awaitable[ResolvedPolicy | None],
]

KINDS: dict[str, KindSpec] = {}
OPTIONS: dict[str, tuple[str, OptionSource]] = {}
_resolver: list[PolicyResolver] = []


def register_kind(spec: KindSpec) -> None:
    KINDS[spec.kind] = spec


def register_options(kind: str, view_key: str, source: OptionSource) -> None:
    """A lookup kind of ``rc5ListOptions``; ``view_key`` is checked like the domain's own read."""
    OPTIONS[kind] = (view_key, source)


def register_policy_resolver(resolver: PolicyResolver) -> None:
    _resolver[:] = [resolver]


def policy_resolver() -> PolicyResolver | None:
    return _resolver[0] if _resolver else None


def domain_present(name: str) -> bool:
    """Whether a domain package (``payables``, ``insight``...) is installed in this build. A missing
    domain is isolated: its operations answer 503 ``dependency_unavailable`` and its feeds say so."""
    from importlib.util import find_spec

    return find_spec(f"app.modules.procurement.{name}") is not None
