"""The catalogue of product modules (docs/HRMS_PORTAL_STORIES.md A-1).

The list lives in code; which modules a company has is data (``organization_modules``). Adding a
module means adding a line here, not a migration.
"""

from dataclasses import dataclass

from app.core.errors import NotFoundError


@dataclass(frozen=True)
class ModuleDef:
    id: str
    name: str
    built: bool = True


MODULES: tuple[ModuleDef, ...] = (
    ModuleDef("crm", "CRM"),
    ModuleDef("hrms", "HRMS"),
)
MODULE_IDS: tuple[str, ...] = tuple(m.id for m in MODULES)


# Permissions that belong to running the organization, not to a product module. Everything else
# held through an organization or project role (leads, sales, finance, ...) is a CRM permission.
ORGANIZATION_PERMISSIONS = frozenset({"users:invite", "users:manage", "roles:manage", "audit:view"})


# The permission that makes someone the head of a module: they manage that module's people and
# nothing else. CRM has no such permission yet; its people are still managed by the Administrator.
MODULE_HEAD_PERMISSIONS: dict[str, str] = {"hrms": "hrms:access_manage"}


def module_of_permissions(permissions: frozenset[str], *, require_all: bool) -> str | None:
    """The module an organization-role route belongs to, or None when it is organization admin.

    A route that accepts any of several permissions counts as organization admin as soon as one of
    them is an organization permission, because those holders are not blocked by a missing module.
    """
    crm = [p for p in permissions if p not in ORGANIZATION_PERMISSIONS]
    if not crm:
        return None
    if not require_all and len(crm) != len(permissions):
        return None
    return "crm"


def module_id_or_404(module_id: str) -> str:
    """Return the id if the module exists, else 404 (the module is not part of the product)."""
    if module_id not in MODULE_IDS:
        raise NotFoundError("Module not found.")
    return module_id
