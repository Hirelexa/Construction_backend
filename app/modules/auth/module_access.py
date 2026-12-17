"""Who may give a module role to someone else.

An Administrator may give any role. Anyone else may only give a role whose permissions they hold
themselves, with one exception: the head of a module (``MODULE_HEAD_PERMISSIONS``) may give any of
that module's built-in roles, because their job is to staff the module.
"""

from app.core.errors import ForbiddenError
from app.modules.auth.auth_service import AuthContext
from app.modules.auth.hrms_roles import HRMS_ROLE_KEYS
from app.modules.auth.models import ModuleRole
from app.modules.auth.modules import MODULE_HEAD_PERMISSIONS
from app.modules.auth.repository import AuthRepository


async def ensure_may_grant_module_role(
    repo: AuthRepository,
    actor: AuthContext,
    module_id: str,
    role: ModuleRole,
    *,
    portal: bool = False,
) -> None:
    actor_role = actor.user.role
    if actor_role is None:
        raise ForbiddenError
    if actor_role.is_system:
        return
    if actor.account is None:
        raise ForbiddenError
    held = await repo.module_permissions(actor.account.id, actor.organization.id, module_id)
    needed = await repo.module_role_permissions(role.id)
    if needed <= held:
        return
    # Whoever manages partners may invite a partner's own login: the portal permission reads only
    # that partner's business, so it need not be held to be given. Anything more must be held.
    if portal and needed - {"partners:portal"} <= held:
        return
    head = MODULE_HEAD_PERMISSIONS.get(module_id)
    if head is not None and head in held and role.key in HRMS_ROLE_KEYS:
        return
    raise ForbiddenError("You cannot assign a role with permissions you do not hold.")
