# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
"""Granting the planning permission keys to existing roles, only when an administrator asks.

New keys are never added to existing roles by a migration: an organization's roles are as its
Administrator set them. This mechanism applies a written mapping (role name -> keys) to one
organization's roles, as a dry run unless told to apply. It is idempotent (a key already held is
left alone), never touches the Administrator role (which resolves to everything in code) and never
touches a user directly. A key that moves money or decides something (``SENSITIVE``) is applied
only with ``allow_sensitive`` and only when the mapping names it explicitly.
"""

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.auth.permissions import ADMINISTRATOR, MODULE_PERMISSIONS
from app.modules.planhub.lookups import SENSITIVE
from app.modules.planhub.service import PLANNING_PREFIXES

TARGETS = (
    ("role_permissions", "roles", "r.is_system IS NOT TRUE"),
    ("module_role_permissions", "module_roles", "r.module_id = 'crm'"),
)


@dataclass
class Grant:
    role: str
    key: str
    table: str
    added: bool


@dataclass
class Report:
    applied: bool
    grants: list[Grant] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def added(self) -> int:
        return sum(1 for g in self.grants if g.added)


def check_mapping(mapping: dict[str, Any], *, allow_sensitive: bool) -> dict[str, list[str]]:
    """The mapping, validated: only planning keys, no Administrator, sensitive keys only if allowed."""
    roles = mapping.get("roles")
    if not isinstance(roles, dict) or not roles:
        raise UnprocessableError(
            'The mapping must look like {"roles": {"Role name": ["key", ...]}}.'
        )
    clean: dict[str, list[str]] = {}
    for role, keys in roles.items():
        if role == ADMINISTRATOR:
            raise UnprocessableError(
                "The Administrator role resolves to every key; it is not mapped."
            )
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise UnprocessableError(f"The keys of '{role}' must be a list of text.")
        for key in keys:
            if key not in MODULE_PERMISSIONS or not key.startswith(PLANNING_PREFIXES):
                raise UnprocessableError(f"'{key}' is not a planning permission.")
            if key in SENSITIVE and not allow_sensitive:
                raise UnprocessableError(
                    f"'{key}' is sensitive: grant it only with explicit authorization (--allow-sensitive)."
                )
        clean[role] = sorted(set(keys))
    return clean


async def apply_mapping(
    session: AsyncSession,
    organization_id: uuid.UUID,
    mapping: dict[str, Any],
    *,
    apply: bool,
    allow_sensitive: bool,
) -> Report:
    clean = check_mapping(mapping, allow_sensitive=allow_sensitive)
    report = Report(applied=apply)
    await session.execute(
        text("SELECT set_config('app.org_id', :o, true)"), {"o": str(organization_id)}
    )
    for role, keys in clean.items():
        for table, parent, where in TARGETS:
            found = (
                await session.execute(
                    text(
                        f"SELECT r.id FROM {parent} r WHERE r.name = :n AND r.organization_id = :o AND {where}"
                    ),
                    {"n": role, "o": organization_id},
                )
            ).all()
            if not found:
                report.skipped.append(f"{role}: no such role in {parent}")
                continue
            for (role_id,) in found:
                for key in keys:
                    has = await session.scalar(
                        text(f"SELECT 1 FROM {table} WHERE role_id = :r AND permission = :k"),
                        {"r": role_id, "k": key},
                    )
                    if has is None and apply:
                        await session.execute(
                            text(
                                f"INSERT INTO {table} (role_id, permission) VALUES (:r, :k) ON CONFLICT DO NOTHING"
                            ),
                            {"r": role_id, "k": key},
                        )
                    report.grants.append(Grant(role, key, table, added=has is None))
    if apply:
        await session.commit()
    else:
        await session.rollback()
    return report
