# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Lookups the planning screens need and no older endpoint offers (supplement 1).

Owners and assignees: any user of the organization with a login, by name, without the user
administration permission. Opening cash source: use ``GET /bank-accounts`` (already there). The
permission catalogue lists every planning key with what it allows and whether the caller holds it,
so a screen can show or hide an action without guessing.
"""

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.auth.permissions import MODULE_PERMISSIONS
from app.modules.planhub.service import PLANNING_PREFIXES
from app.modules.planhub.support import require_project

# Keys that move money or change what is owed: never granted to a role automatically.
SENSITIVE = frozenset(
    {
        "billing:approve",
        "billing:issue",
        "billing:submit",
        "payment_evidence:verify",
        "payment_evidence:confirm",
        "refunds:approve",
        "refunds:action",
        "certification:certify",
        "certification:revoke",
        "certification:adjust",
        "loans:request",
        "sales_planning:approve",
        "sales_planning:activate",
        "marketing_planning:approve",
        "planning:configure",
        "fpna_budget:act",
        "fpna_transfer:act",
        "fpna_revenue:act",
        "fpna_debt:act",
        "fpna_debt:record",
        "fpna_fundtransfer:act",
        "fpna_fundtransfer:record",
        "fpna_fundtransfer:reverse",
        "fpna_bank:act",
        "fpna_close:act",
        "fpna_close:reopen",
        "fpna_reconcile:resolve",
        "fpna_report:export",
    }
)
VERBS = {
    "view": "See",
    "create": "Create",
    "edit": "Change",
    "action": "Move through its states",
    "submit": "Submit for approval",
    "approve": "Approve or return",
    "activate": "Activate or complete",
    "issue": "Issue invoices from",
    "verify": "Verify",
    "confirm": "Confirm bank clearance of",
    "assign": "Assign",
    "request": "Request disbursement from",
    "calculate": "Run",
    "import": "Import",
    "export": "Export",
    "review": "Review",
    "audit": "Read the audit trail of",
    "resolve": "Resolve",
    "configure": "Configure",
    "upload": "Upload files for",
    "download": "Download files of",
    "certify": "Certify or revise",
    "revoke": "Revoke",
    "adjust": "Decide adjustment proposals of",
}


class Lookup(c.Wire):
    id: c.Id
    name: c.Name


class LookupPage(c.Wire):
    items: list[Lookup]
    next_cursor: c.Text | None


class PermissionInfo(c.Wire):
    key: c.Name
    module: c.Name
    action: c.Name
    description: c.Text
    sensitive: c.Flag
    held: c.Flag


class PermissionCatalogue(c.Wire):
    project_id: c.Id
    permissions: list[PermissionInfo]


class LookupService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def users(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        q: str | None,
        cursor: str | None,
        limit: int,
    ) -> LookupPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        after = decode_cursor(cursor, 2)
        pattern = f"%{q.strip().replace('%', '').replace('_', '')}%" if q else None
        rows = list(
            (
                await self.session.execute(
                    text(
                        "SELECT id, name FROM users WHERE organization_id = :o"
                        " AND (CAST(:q AS text) IS NULL OR name ILIKE CAST(:q AS text))"
                        " AND (CAST(:an AS text) IS NULL OR (name, id) > (CAST(:an AS text),"
                        " CAST(:ai AS uuid))) ORDER BY name, id LIMIT :n"
                    ),
                    {
                        "o": org,
                        "q": pattern,
                        "an": after[0] if after else None,
                        "ai": after[1] if after else None,
                        "n": limit + 1,
                    },
                )
            ).all()
        )
        page = rows[:limit]
        try:
            return LookupPage(
                items=[Lookup(id=r.id, name=r.name[:160]) for r in page],
                next_cursor=encode_cursor(page[-1].name, page[-1].id)
                if len(rows) > limit
                else None,
            )
        except ValueError as exc:  # pragma: no cover - a name outside the bounds
            raise UnprocessableError("A user name could not be shown.") from exc

    async def catalogue(self, caller: ModuleCaller, project_id: uuid.UUID) -> PermissionCatalogue:
        await require_project(self.session, caller.organization_id, project_id)
        out = []
        for key in sorted(k for k in MODULE_PERMISSIONS if k.startswith(PLANNING_PREFIXES)):
            module, action = key.split(":")
            out.append(
                PermissionInfo(
                    key=key,
                    module=module,
                    action=action,
                    description=f"{VERBS.get(action, action.capitalize())} {module.replace('_', ' ')}",
                    sensitive=key in SENSITIVE,
                    held=caller.can(key),
                )
            )
        return PermissionCatalogue(project_id=project_id, permissions=out)
