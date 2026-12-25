"""HTTP only: RC4.3.2. Every operation id starts with ``rc432`` and none replaces an earlier one."""

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core.errors import UnprocessableError
from app.core.pagination import PageQuery
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna.automation import Rc432AutomationInput, Rc432AutomationRunPage
from app.modules.fpna.contract import Rc4Error
from app.modules.fpna.rc4_access_impact import Rc432AccessImpactFilter, Rc432AccessImpactPage
from app.modules.fpna.rc432 import (
    Rc432ApproverPage,
    Rc432Policy,
    Rc432PolicyAction,
    Rc432PolicyInput,
    Rc432PolicyPage,
    Rc432Simulation,
    Rc432SimulationInput,
    Rc432Validation,
)
from app.modules.fpna.rc432_access import (
    Rc432AccessDecision,
    Rc432AccessRequest,
    Rc432AccessRequestInput,
    Rc432AccessRequestPage,
    Rc432PersonPage,
)
from app.modules.fpna.rc432_budget import (
    Rc432BudgetPolicy,
    Rc432BudgetPolicyInput,
    Rc432BudgetPolicyPage,
    Rc432BudgetPool,
    Rc432CarryBalancePage,
    Rc432CarryExtension,
    Rc432ExtensionDecision,
    Rc432ExtensionRequest,
    Rc432LedgerEntry,
    Rc432PoolReleaseInput,
    Rc432Recommendation,
    Rc432RecommendationAction,
    Rc432RecommendationPage,
    Rc432Reconciliation,
    Rc432UnusedInput,
    Rc432UnusedPreview,
)
from app.modules.fpna.rc432_reads import (
    Rc432ClassifiedCashPage,
    Rc432CollectionPage,
    Rc432ExportPage,
)
from app.modules.fpna.scope import scoped_gate
from app.modules.fpna.service import Rc4Service
from app.modules.planhub.interface import respond

router = APIRouter(prefix="/projects/{project_id}/fpna", tags=["rc4_3_2"])
ERR: dict[int | str, dict[str, object]] = {
    c: {"model": Rc4Error, "description": d}
    for c, d in (
        (403, "Forbidden"),
        (404, "Missing or outside scope"),
        (409, "Stale version, wrong state or duplicate"),
        (422, "Validation failed"),
    )
}
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)]


def _service(session: SessionDep) -> Rc4Service:
    return Rc4Service(session)


Service = Annotated[Rc4Service, Depends(_service)]
SETUP_VIEW = scoped_gate("closed", "fpna_setup:view")
SETUP_MANAGE = scoped_gate("closed", "fpna_setup:manage")
CASH_VIEW = scoped_gate("rc432ListCollections", "fpna_cash:view")
CASH_CLASS = scoped_gate("rc432ListClassifiedCash", "fpna_cash:view")
EXPORTS = scoped_gate("rc432ListExports", "fpna_report:export")
BUDGET_VIEW = scoped_gate("rc432ListBudgetPolicies", "fpna_budget:view")
# Unused-budget policies are configuration, not money: whoever may read budgets, or read or manage
# policies, may list them (a policy manager creates them, so a policy manager can see what they made).
# Holding a policy key alone opens no budget figure; every budget read still needs fpna_budget:view.
POLICY_LIST_KEYS = ("fpna_budget:view", "fpna_policy:view", "fpna_policy:manage")
BUDGET_POLICY_LIST = scoped_gate("rc432ListBudgetPolicies", *POLICY_LIST_KEYS, any_of=True)
# Decision (4): the preparer (fpna_policy:manage) withdraws a draft; the approver (fpna_budget:act, the
# Finance Head) activates, rejects or retires; the service refuses the preparer activating their own.
BUDGET_POLICY_GET = scoped_gate("rc432GetBudgetPolicy", *POLICY_LIST_KEYS, any_of=True)
POLICY_DECIDE_KEYS = ("fpna_policy:manage", "fpna_budget:act")
BUDGET_POLICY_ACT = scoped_gate("closed", *POLICY_DECIDE_KEYS, any_of=True)
BUDGET_EDIT = scoped_gate("rc432PreviewUnusedAction", "fpna_budget:edit")
RETAIN = scoped_gate("rc432RetainUnused", "fpna_budget:edit")
EXTEND = scoped_gate("rc432RequestCarryExtension", "fpna_budget:edit")
EXTEND_DECIDE = scoped_gate("rc432DecideCarryExtension", "fpna_budget:act")
POOL_VIEW = scoped_gate("closed", "fpna_budget:view")
POOL_EDIT = scoped_gate("closed", "fpna_budget:edit")
POLICY_VIEW = scoped_gate("closed", "fpna_policy:view")
POLICY_MANAGE = scoped_gate("closed", "fpna_policy:manage")
# Automation has its own keys (RC4 final.2), separate from financial insight access: view reads the runs,
# run starts them, manage configures automation and includes both. A run row holds a rule, a period, a
# status and counts only, never an insight's figures; insights stay behind fpna_insight:view.
AUTOMATION_RUN_KEYS = ("fpna_automation:view", "fpna_automation:run", "fpna_automation:manage")
AUTOMATION_RUNS = scoped_gate("closed", *AUTOMATION_RUN_KEYS, any_of=True)
AUTOMATION_START_KEYS = ("fpna_automation:run", "fpna_automation:manage")
AUTOMATION_START = scoped_gate("closed", *AUTOMATION_START_KEYS, any_of=True)
# D-11: an organization-wide review, so only an all-departments holder with the dedicated key reads it
ACCESS_IMPACT = scoped_gate("closed", "fpna_access:impact")
Limit = Annotated[int, Query(ge=1, le=100)]


def perm(key: str) -> dict[str, str]:
    return {"x-permission": key}


@router.post(
    "/unused-retentions",
    operation_id="rc432RetainUnused",
    status_code=201,
    response_model=Rc432LedgerEntry,
    responses=ERR,
    openapi_extra=perm("fpna_budget:edit"),
)
async def rc432_retain_unused(
    project_id: UUID, body: Rc432UnusedInput, idempotency_key: Key,
    caller: Annotated[ModuleCaller, RETAIN], service: Service,
) -> JSONResponse:  # fmt: skip
    return respond(await service.rc432_retain_unused(caller, project_id, body, idempotency_key))


@router.get(
    "/budget-pool",
    operation_id="rc432GetBudgetPool",
    response_model=Rc432BudgetPool,
    responses=ERR,
    openapi_extra=perm("fpna_budget:view"),
)
async def rc432_get_budget_pool(
    project_id: UUID, caller: Annotated[ModuleCaller, POOL_VIEW], service: Service,
    cursor: str | None = None, limit: Limit = 50,
) -> Rc432BudgetPool:  # fmt: skip
    return await service.rc432_get_budget_pool(caller, project_id, cursor=cursor, limit=limit)


@router.post(
    "/budget-pool/release-preview",
    operation_id="rc432PreviewPoolRelease",
    response_model=Rc432UnusedPreview,
    responses=ERR,
    openapi_extra=perm("fpna_budget:edit"),
)
async def rc432_preview_pool_release(
    project_id: UUID, body: Rc432PoolReleaseInput, idempotency_key: Key,
    caller: Annotated[ModuleCaller, POOL_EDIT], service: Service,
) -> Rc432UnusedPreview:  # fmt: skip
    return await service.rc432_preview_pool_release(caller, project_id, body)


@router.post(
    "/carry-balances/{balance_id}/extensions",
    operation_id="rc432RequestCarryExtension",
    status_code=201,
    response_model=Rc432CarryExtension,
    responses=ERR,
    openapi_extra=perm("fpna_budget:edit"),
)
async def rc432_request_carry_extension(
    project_id: UUID, balance_id: UUID, body: Rc432ExtensionRequest, idempotency_key: Key,
    caller: Annotated[ModuleCaller, EXTEND], service: Service,
) -> JSONResponse:  # fmt: skip
    return respond(
        await service.rc432_request_carry_extension(
            caller, project_id, balance_id, body, idempotency_key
        )
    )


@router.post(
    "/carry-extensions/{extension_id}/actions",
    operation_id="rc432DecideCarryExtension",
    response_model=Rc432CarryExtension,
    responses=ERR,
    openapi_extra=perm("fpna_budget:act"),
)
async def rc432_decide_carry_extension(
    project_id: UUID, extension_id: UUID, body: Rc432ExtensionDecision, idempotency_key: Key,
    caller: Annotated[ModuleCaller, EXTEND_DECIDE], service: Service,
) -> JSONResponse:  # fmt: skip
    return respond(
        await service.rc432_decide_carry_extension(
            caller, project_id, extension_id, body, idempotency_key
        )
    )


@router.get(
    "/approval-policy-approvers",
    operation_id="rc432ListPolicyApprovers",
    response_model=Rc432ApproverPage,
    responses=ERR,
    openapi_extra=perm("fpna_policy:manage"),
)
async def rc432_list_policy_approvers(
    project_id: UUID, transaction_type: str, caller: Annotated[ModuleCaller, POLICY_MANAGE], service: Service,
    kind: Annotated[str, Query(pattern="^(user|role)$")] = "user",
    search: Annotated[str, Query(min_length=1, max_length=200)] | None = None,
    cursor: str | None = None, limit: Limit = 50,
) -> Rc432ApproverPage:  # fmt: skip
    return await service.rc432_list_policy_approvers(
        caller,
        project_id,
        transaction_type=transaction_type,
        kind=kind,
        search=search,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/approval-policies",
    operation_id="rc432ListApprovalPolicies",
    response_model=Rc432PolicyPage,
    responses=ERR,
    openapi_extra=perm("fpna_policy:view"),
)
async def rc432_list_policies(
    project_id: UUID, caller: Annotated[ModuleCaller, POLICY_VIEW], service: Service,
    transaction_type: str | None = None, status: str | None = None, cursor: str | None = None, limit: Limit = 50,
) -> Rc432PolicyPage:  # fmt: skip
    return await service.rc432_list_policies(
        caller,
        project_id,
        transaction_type=transaction_type,
        status=status,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "/approval-policies",
    operation_id="rc432CreateApprovalPolicy",
    status_code=201,
    response_model=Rc432Policy,
    responses=ERR,
    openapi_extra=perm("fpna_policy:manage"),
)
async def rc432_create_policy(
    project_id: UUID,
    body: Rc432PolicyInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, POLICY_MANAGE],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc432_create_policy(caller, project_id, body, idempotency_key))


@router.post(
    "/approval-policies/validate",
    operation_id="rc432ValidateApprovalPolicy",
    response_model=Rc432Validation,
    responses=ERR,
    openapi_extra=perm("fpna_policy:manage"),
)
async def rc432_validate_policy(
    project_id: UUID,
    body: Rc432PolicyInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, POLICY_MANAGE],
    service: Service,
) -> Rc432Validation:
    return await service.rc432_validate(caller, project_id, body)


@router.post(
    "/approval-policies/simulate",
    operation_id="rc432SimulateApproval",
    response_model=Rc432Simulation,
    responses=ERR,
    openapi_extra=perm("fpna_policy:view"),
)
async def rc432_simulate(
    project_id: UUID,
    body: Rc432SimulationInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, POLICY_VIEW],
    service: Service,
) -> Rc432Simulation:
    return await service.rc432_simulate(caller, project_id, body)


@router.get(
    "/approval-policies/{id}",
    operation_id="rc432GetApprovalPolicy",
    response_model=Rc432Policy,
    responses=ERR,
    openapi_extra=perm("fpna_policy:view"),
)
async def rc432_get_policy(
    project_id: UUID, id: UUID, caller: Annotated[ModuleCaller, POLICY_VIEW], service: Service
) -> Rc432Policy:
    return await service.rc432_get_policy(caller, project_id, id)


@router.put(
    "/approval-policies/{id}",
    operation_id="rc432UpdateApprovalPolicy",
    response_model=Rc432Policy,
    responses=ERR,
    openapi_extra=perm("fpna_policy:manage"),
)
async def rc432_update_policy(
    project_id: UUID,
    id: UUID,
    body: Rc432PolicyInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, POLICY_MANAGE],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc432_update_policy(caller, project_id, id, body, idempotency_key))


@router.post(
    "/approval-policies/{id}/actions",
    operation_id="rc432ActApprovalPolicy",
    response_model=Rc432Policy,
    responses=ERR,
    openapi_extra=perm("fpna_policy:manage"),
)
async def rc432_act_policy(
    project_id: UUID,
    id: UUID,
    body: Rc432PolicyAction,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, POLICY_MANAGE],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc432_act_policy(caller, project_id, id, body, idempotency_key))


@router.get(
    "/approval-policies/{id}/versions",
    operation_id="rc432ListApprovalPolicyVersions",
    response_model=Rc432PolicyPage,
    responses=ERR,
    openapi_extra=perm("fpna_policy:view"),
)
async def rc432_policy_versions(
    project_id: UUID,
    id: UUID,
    caller: Annotated[ModuleCaller, POLICY_VIEW],
    service: Service,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Rc432PolicyPage:
    return await service.rc432_policy_versions(caller, project_id, id, cursor=cursor, limit=limit)


@router.post(
    "/access-requests",
    operation_id="rc432RequestAccess",
    status_code=201,
    response_model=Rc432AccessRequest,
    responses=ERR,
    openapi_extra=perm("fpna_setup:manage"),
)
async def rc432_request_access(
    project_id: UUID,
    body: Rc432AccessRequestInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, SETUP_MANAGE],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc432_request_access(caller, project_id, body, idempotency_key))


@router.get(
    "/access-requests",
    operation_id="rc432ListAccessRequests",
    response_model=Rc432AccessRequestPage,
    responses=ERR,
    openapi_extra=perm("fpna_setup:view"),
)
async def rc432_list_access_requests(
    project_id: UUID, caller: Annotated[ModuleCaller, SETUP_VIEW], service: Service,
    status: str | None = None, user_id: UUID | None = None, cursor: str | None = None, limit: Limit = 50,
) -> Rc432AccessRequestPage:  # fmt: skip
    return await service.rc432_list_access_requests(
        caller, project_id, status=status, user_id=user_id, cursor=cursor, limit=limit
    )


@router.post(
    "/access-requests/{id}/actions",
    operation_id="rc432DecideAccessRequest",
    response_model=Rc432AccessRequest,
    responses=ERR,
    openapi_extra=perm("fpna_setup:manage"),
)
async def rc432_decide_access(
    project_id: UUID,
    id: UUID,
    body: Rc432AccessDecision,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, SETUP_MANAGE],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc432_decide_access(caller, project_id, id, body, idempotency_key))


@router.get(
    "/access-people",
    operation_id="rc432SearchPeople",
    response_model=Rc432PersonPage,
    responses=ERR,
    openapi_extra=perm("fpna_setup:manage"),
)
async def rc432_search_people(
    project_id: UUID, caller: Annotated[ModuleCaller, SETUP_MANAGE], service: Service,
    search: Annotated[str | None, Query(max_length=100)] = None, department_id: UUID | None = None,
    user_id: UUID | None = None, cursor: str | None = None, limit: Limit = 50,
) -> Rc432PersonPage:  # fmt: skip
    return await service.rc432_search_people(
        caller,
        project_id,
        search=search,
        department_id=department_id,
        user_id=user_id,
        cursor=cursor,
        limit=limit,
    )


def _impact_filter(
    request: Request, role_id: UUID | None = None, affected_only: bool = False
) -> Rc432AccessImpactFilter:
    """The query is closed like a body (extra="forbid"): an unknown parameter is refused, not ignored."""
    unknown = set(request.query_params) - {"role_id", "affected_only", "limit", "offset"}
    if unknown:
        raise UnprocessableError(f"Unknown query parameter: {', '.join(sorted(unknown))}.")
    return Rc432AccessImpactFilter(role_id=role_id, affected_only=affected_only)


@router.get(
    "/access-impact",
    operation_id="rc432ListAccessImpact",
    response_model=Rc432AccessImpactPage,
    responses=ERR,
    openapi_extra=perm("fpna_access:impact"),
)
async def rc432_list_access_impact(
    project_id: UUID,
    page: PageQuery,
    flt: Annotated[Rc432AccessImpactFilter, Depends(_impact_filter)],
    caller: Annotated[ModuleCaller, ACCESS_IMPACT],
    service: Service,
) -> Rc432AccessImpactPage:
    return await service.rc432_access_impact(caller, project_id, page, flt)


@router.get(
    "/exports",
    operation_id="rc432ListExports",
    response_model=Rc432ExportPage,
    responses=ERR,
    openapi_extra=perm("fpna_report:export"),
)
async def rc432_list_exports(
    project_id: UUID, caller: Annotated[ModuleCaller, EXPORTS], service: Service,
    status: str | None = None, cursor: str | None = None, limit: Limit = 50,
) -> Rc432ExportPage:  # fmt: skip
    return await service.rc432_list_exports(
        caller, project_id, status=status, cursor=cursor, limit=limit
    )


@router.get(
    "/collections",
    operation_id="rc432ListCollections",
    response_model=Rc432CollectionPage,
    responses=ERR,
    openapi_extra=perm("fpna_cash:view"),
)
async def rc432_list_collections(
    project_id: UUID, caller: Annotated[ModuleCaller, CASH_VIEW], service: Service, as_of: date,
    status: str | None = None, scope: Annotated[str, Query(pattern="^(project|organization)$")] = "project",
    cursor: str | None = None, limit: Limit = 50,
) -> Rc432CollectionPage:  # fmt: skip
    return await service.rc432_list_collections(
        caller, project_id, as_of=as_of, status=status, scope=scope, cursor=cursor, limit=limit
    )


@router.get(
    "/cash-classified",
    operation_id="rc432ListClassifiedCash",
    response_model=Rc432ClassifiedCashPage,
    responses=ERR,
    openapi_extra=perm("fpna_cash:view"),
)
async def rc432_list_classified_cash(
    project_id: UUID, caller: Annotated[ModuleCaller, CASH_CLASS], service: Service, start: date, end: date,
    scope: Annotated[str, Query(pattern="^(project|organization)$")] = "project", direction: str | None = None,
    classification: str | None = None, include_internal: bool = False, cursor: str | None = None, limit: Limit = 50,
) -> Rc432ClassifiedCashPage:  # fmt: skip
    return await service.rc432_list_classified_cash(
        caller, project_id, start=start, end=end, scope=scope, direction=direction, classification=classification,
        include_internal=include_internal, cursor=cursor, limit=limit,
    )  # fmt: skip


@router.get(
    "/budget-policies",
    operation_id="rc432ListBudgetPolicies",
    response_model=Rc432BudgetPolicyPage,
    responses=ERR,
    openapi_extra={**perm("fpna_budget:view"), "x-permission-any": list(POLICY_LIST_KEYS)},
)
async def rc432_list_budget_policies(
    project_id: UUID, caller: Annotated[ModuleCaller, BUDGET_POLICY_LIST], service: Service,
    status: str | None = None, cursor: str | None = None, limit: Limit = 50,
) -> Rc432BudgetPolicyPage:  # fmt: skip
    return await service.rc432_list_budget_policies(
        caller, project_id, status=status, cursor=cursor, limit=limit
    )


@router.post(
    "/budget-policies",
    operation_id="rc432CreateBudgetPolicy",
    status_code=201,
    response_model=Rc432BudgetPolicy,
    responses=ERR,
    openapi_extra=perm("fpna_policy:manage"),
)
async def rc432_create_budget_policy(
    project_id: UUID,
    body: Rc432BudgetPolicyInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, POLICY_MANAGE],
    service: Service,
) -> JSONResponse:
    return respond(
        await service.rc432_create_budget_policy(caller, project_id, body, idempotency_key)
    )


@router.get(
    "/budget-policies/{id}",
    operation_id="rc432GetBudgetPolicy",
    response_model=Rc432BudgetPolicy,
    responses=ERR,
    openapi_extra={**perm("fpna_budget:view"), "x-permission-any": list(POLICY_LIST_KEYS)},
)
async def rc432_get_budget_policy(
    project_id: UUID, id: UUID, caller: Annotated[ModuleCaller, BUDGET_POLICY_GET], service: Service
) -> Rc432BudgetPolicy:
    return await service.rc432_get_budget_policy(caller, project_id, id)


@router.put(
    "/budget-policies/{id}",
    operation_id="rc432UpdateBudgetPolicy",
    response_model=Rc432BudgetPolicy,
    responses=ERR,
    openapi_extra=perm("fpna_policy:manage"),
)
async def rc432_update_budget_policy(
    project_id: UUID,
    id: UUID,
    body: Rc432BudgetPolicyInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, POLICY_MANAGE],
    service: Service,
) -> JSONResponse:
    return respond(
        await service.rc432_update_budget_policy(caller, project_id, id, body, idempotency_key)
    )


@router.post(
    "/budget-policies/{id}/actions",
    operation_id="rc432ActBudgetPolicy",
    response_model=Rc432BudgetPolicy,
    responses=ERR,
    openapi_extra={**perm("fpna_policy:manage"), "x-permission-any": list(POLICY_DECIDE_KEYS)},
)
async def rc432_act_budget_policy(
    project_id: UUID,
    id: UUID,
    body: Rc432PolicyAction,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, BUDGET_POLICY_ACT],
    service: Service,
) -> JSONResponse:
    return respond(
        await service.rc432_act_budget_policy(caller, project_id, id, body, idempotency_key)
    )


@router.get(
    "/budget-recommendations",
    operation_id="rc432ListBudgetRecommendations",
    response_model=Rc432RecommendationPage,
    responses=ERR,
    openapi_extra=perm("fpna_budget:view"),
)
async def rc432_list_recommendations(
    project_id: UUID, caller: Annotated[ModuleCaller, BUDGET_VIEW], service: Service,
    status: str | None = None, month: Annotated[str | None, Query(pattern="^[0-9]{4}-(0[1-9]|1[0-2])$")] = None,
    cursor: str | None = None, limit: Limit = 50,
) -> Rc432RecommendationPage:  # fmt: skip
    return await service.rc432_list_recommendations(
        caller, project_id, status=status, month=month, cursor=cursor, limit=limit
    )


@router.post(
    "/budget-recommendations/{id}/actions",
    operation_id="rc432ActBudgetRecommendation",
    response_model=Rc432Recommendation,
    responses=ERR,
    openapi_extra=perm("fpna_budget:edit"),
)
async def rc432_act_recommendation(
    project_id: UUID,
    id: UUID,
    body: Rc432RecommendationAction,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, BUDGET_EDIT],
    service: Service,
) -> JSONResponse:
    return respond(
        await service.rc432_act_recommendation(caller, project_id, id, body, idempotency_key)
    )


@router.post(
    "/unused-actions/preview",
    operation_id="rc432PreviewUnusedAction",
    response_model=Rc432UnusedPreview,
    responses=ERR,
    openapi_extra=perm("fpna_budget:edit"),
)
async def rc432_preview_unused(
    project_id: UUID,
    body: Rc432UnusedInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, BUDGET_EDIT],
    service: Service,
) -> Rc432UnusedPreview:
    return await service.rc432_preview_unused(caller, project_id, body)


@router.get(
    "/budgets/{id}/annual-reconciliation",
    operation_id="rc432GetAnnualReconciliation",
    response_model=Rc432Reconciliation,
    responses=ERR,
    openapi_extra=perm("fpna_budget:view"),
)
async def rc432_annual_reconciliation(
    project_id: UUID, id: UUID, caller: Annotated[ModuleCaller, BUDGET_VIEW], service: Service
) -> Rc432Reconciliation:
    return await service.rc432_annual_reconciliation(caller, project_id, id)


@router.get(
    "/automation/runs",
    operation_id="rc432ListAutomationRuns",
    response_model=Rc432AutomationRunPage,
    responses=ERR,
    openapi_extra={**perm("fpna_automation:view"), "x-permission-any": list(AUTOMATION_RUN_KEYS)},
)
async def rc432_list_runs(
    project_id: UUID, caller: Annotated[ModuleCaller, AUTOMATION_RUNS], service: Service,
    rule: str | None = None, cursor: str | None = None, limit: Limit = 50,
) -> Rc432AutomationRunPage:  # fmt: skip
    return await service.rc432_list_runs(caller, project_id, rule=rule, cursor=cursor, limit=limit)


@router.post(
    "/automation/runs",
    operation_id="rc432RunAutomation",
    status_code=202,
    response_model=Rc432AutomationRunPage,
    responses=ERR,
    openapi_extra={**perm("fpna_automation:run"), "x-permission-any": list(AUTOMATION_START_KEYS)},
)
async def rc432_run_automation(
    project_id: UUID,
    body: Rc432AutomationInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, AUTOMATION_START],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc432_run_automation(caller, project_id, body, idempotency_key))


@router.get(
    "/carry-balances",
    operation_id="rc432ListCarryBalances",
    response_model=Rc432CarryBalancePage,
    responses=ERR,
    openapi_extra=perm("fpna_budget:view"),
)
async def rc432_list_carry_balances(
    project_id: UUID, caller: Annotated[ModuleCaller, BUDGET_VIEW], service: Service,
    status: str | None = None, month: Annotated[str | None, Query(pattern="^[0-9]{4}-(0[1-9]|1[0-2])$")] = None,
    cursor: str | None = None, limit: Limit = 50,
) -> Rc432CarryBalancePage:  # fmt: skip
    return await service.rc432_list_carry_balances(
        caller, project_id, status=status, month=month, cursor=cursor, limit=limit
    )
