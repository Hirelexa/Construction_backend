"""HTTP only: scenarios and cash flow forecasts (RC2). The rules are in ``service``."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core import planning_contract as c
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.forecast.service import ForecastService
from app.modules.planhub.interface import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond

router = APIRouter(prefix="/projects/{project_id}", tags=["forecast"], responses=STANDARD_ERRORS)
View = require_module_caller("crm", "forecast:view")
Create = require_module_caller("crm", "forecast:create")
Edit = require_module_caller("crm", "forecast:edit")
Calculate = require_module_caller("crm", "forecast:calculate")
CollectionsView = require_module_caller("crm", "collections:view")


def _service(session: SessionDep) -> ForecastService:
    return ForecastService(session)


Service = Annotated[ForecastService, Depends(_service)]


@router.get("/forecast-scenarios", response_model=c.ScenarioPage, operation_id="listScenarios")
async def list_scenarios(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    sales_plan_id: uuid.UUID | None = None,
) -> c.ScenarioPage:
    return await service.list_scenarios(
        caller, project_id, cursor=cursor, limit=limit, sales_plan_id=sales_plan_id
    )


@router.post(
    "/forecast-scenarios",
    response_model=c.Scenario,
    status_code=201,
    operation_id="createScenario",
)
async def create_scenario(
    project_id: uuid.UUID,
    body: c.ScenarioDraft,
    service: Service,
    caller: Annotated[ModuleCaller, Create],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create_scenario(caller, project_id, body, idempotency_key))


@router.post(
    "/forecast-scenarios/compare", response_model=c.Comparison, operation_id="compareScenarios"
)
async def compare_scenarios(
    project_id: uuid.UUID,
    body: c.ComparisonInput,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.compare(caller, project_id, body, idempotency_key))


@router.get("/forecast-scenarios/{id}", response_model=c.Scenario, operation_id="getScenario")
async def get_scenario(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
) -> c.Scenario:
    return await service.get_scenario(caller, project_id, id)


@router.patch("/forecast-scenarios/{id}", response_model=c.Scenario, operation_id="updateScenario")
async def update_scenario(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.ScenarioUpdate,
    service: Service,
    caller: Annotated[ModuleCaller, Edit],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.update_scenario(caller, project_id, id, body, idempotency_key))


@router.post(
    "/cashflow-forecasts/recalculate",
    response_model=c.JobAccepted,
    status_code=202,
    operation_id="recalculate",
)
async def recalculate(
    project_id: uuid.UUID,
    body: c.Recalculate,
    service: Service,
    caller: Annotated[ModuleCaller, Calculate],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.recalculate(caller, project_id, body, idempotency_key))


@router.get("/forecast-jobs/{job_id}", response_model=c.Job, operation_id="getForecastJob")
async def get_forecast_job(
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
) -> c.Job:
    return await service.get_job(caller, project_id, job_id)


@router.get(
    "/cashflow-forecasts/latest",
    response_model=c.Forecast,
    operation_id="getLatestForecast",
    tags=["rc3"],
)
async def get_latest_forecast(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    scenario_id: uuid.UUID | None = None,
) -> c.Forecast:
    """RC3: the newest forecast of the project (or one scenario); no id to remember."""
    return await service.latest_forecast(caller, project_id, scenario_id)


@router.get("/cashflow-forecasts/{id}", response_model=c.Forecast, operation_id="getForecast")
async def get_forecast(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
) -> c.Forecast:
    return await service.get_forecast(caller, project_id, id)


@router.get(
    "/cashflow-forecasts/{id}/entries",
    response_model=c.EntryPage,
    operation_id="listForecastEntries",
)
async def list_forecast_entries(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    period: date | None = None,
    stage: c.Stage | None = None,
    source_type: str | None = None,
    source_id: uuid.UUID | None = None,
    direction: c.Direction | None = None,
) -> c.EntryPage:
    return await service.list_entries(
        caller,
        project_id,
        id,
        cursor=cursor,
        limit=limit,
        period=period,
        stage=stage,
        source_type=source_type,
        source_id=source_id,
        direction=direction,
    )


@router.get("/collection-forecasts", response_model=c.EntryPage, operation_id="collections")
async def collection_forecasts(
    project_id: uuid.UUID,
    forecast_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, CollectionsView],
    cursor: Cursor = None,
    limit: Limit = 50,
    tower_id: uuid.UUID | None = None,
    booking_id: uuid.UUID | None = None,
    stage: c.Stage | None = None,
    cohort: date | None = None,
) -> c.EntryPage:
    return await service.list_entries(
        caller,
        project_id,
        forecast_id,
        cursor=cursor,
        limit=limit,
        stage=stage,
        tower_id=tower_id,
        booking_id=booking_id,
        cohort=cohort,
        receipts_only=True,
    )


@router.get("/funding-requirements", response_model=c.Funding, operation_id="funding")
async def funding_requirements(
    project_id: uuid.UUID,
    forecast_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
) -> c.Funding:
    return await service.funding(caller, project_id, forecast_id)


@router.get("/financial-health", response_model=c.Health, operation_id="financialHealth")
async def financial_health(
    project_id: uuid.UUID,
    forecast_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
) -> c.Health:
    return await service.health(caller, project_id, forecast_id)


# --- RC3: outflows, runs and the consolidated forecast ------------------------------------------

from app.modules.forecast.rc3 import (  # noqa: E402
    Consolidated,
    ForecastRunPage,
    ForecastSettingsOut,
    ForecastSettingsPatch,
    OutflowEntryPage,
    OutflowSummary,
    Rc3Forecast,
    Rc3Settings,
)


def _rc3(session: SessionDep) -> Rc3Forecast:
    return Rc3Forecast(session)


Rc3 = Annotated[Rc3Forecast, Depends(_rc3)]
rc3_router = APIRouter(tags=["rc3"], responses=STANDARD_ERRORS)


@router.get(
    "/cashflow-forecasts/{id}/outflows",
    response_model=OutflowSummary,
    operation_id="getOutflowSummary",
    tags=["rc3"],
)
async def get_outflow_summary(
    project_id: uuid.UUID, id: uuid.UUID, service: Rc3, caller: Annotated[ModuleCaller, View]
) -> OutflowSummary:
    """RC3: outflows by how far each has got (planned to cleared), per source, with completeness."""
    return await service.outflows(caller, project_id, id)


@router.get(
    "/cashflow-forecasts/{id}/outflow-entries",
    response_model=OutflowEntryPage,
    operation_id="listOutflowEntries",
    tags=["rc3"],
)
async def list_outflow_entries(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Rc3,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    source_type: str | None = None,
    source_id: uuid.UUID | None = None,
    category: str | None = None,
    basis: str | None = None,
) -> OutflowEntryPage:
    return await service.outflow_entries(
        caller,
        project_id,
        id,
        cursor=cursor,
        limit=limit,
        source_type=source_type,
        source_id=source_id,
        category=category,
        basis=basis,
    )


@router.get(
    "/cashflow-forecast-runs",
    response_model=ForecastRunPage,
    operation_id="listForecastRuns",
    tags=["rc3"],
)
async def list_forecast_runs(
    project_id: uuid.UUID,
    service: Rc3,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    scenario_id: uuid.UUID | None = None,
) -> ForecastRunPage:
    return await service.runs(
        caller, project_id, cursor=cursor, limit=limit, scenario_id=scenario_id
    )


@rc3_router.get(
    "/cashflow-consolidated", response_model=Consolidated, operation_id="getConsolidatedForecast"
)
async def get_consolidated(
    service: Rc3, caller: Annotated[ModuleCaller, View], scenario_kind: str = "baseline"
) -> Consolidated:
    return await service.consolidated(caller, scenario_kind=scenario_kind)


def _settings(session: SessionDep) -> Rc3Settings:
    return Rc3Settings(session)


SettingsSvc = Annotated[Rc3Settings, Depends(_settings)]


@router.get(
    "/forecast-settings",
    response_model=ForecastSettingsOut,
    operation_id="getForecastSettings",
    tags=["rc3"],
)
async def get_forecast_settings(
    project_id: uuid.UUID, service: SettingsSvc, caller: Annotated[ModuleCaller, View]
) -> ForecastSettingsOut:
    return await service.get(caller, project_id)


@router.patch(
    "/forecast-settings",
    response_model=ForecastSettingsOut,
    operation_id="updateForecastSettings",
    tags=["rc3"],
)
async def update_forecast_settings(
    project_id: uuid.UUID,
    body: ForecastSettingsPatch,
    service: SettingsSvc,
    caller: Annotated[ModuleCaller, Edit],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.update(caller, project_id, body, idempotency_key))
