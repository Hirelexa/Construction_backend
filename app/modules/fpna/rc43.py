"""RC4.3: bank-match drafts that can be corrected, department scope, and forecast calculation versions.

* A match is prepared and corrected by one person (``fpna_bank:match``), sent by the maker
  (``fpna_bank:submit``) and decided by someone else (``fpna_bank:act``).
* A person can be limited to some departments (see ``scope.py``); this module manages those limits.
* Every new forecast snapshot keeps how it was made; a snapshot made before that says so.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, text

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.forecast.models import CashflowForecast, ForecastVersion
from app.modules.fpna import calc
from app.modules.fpna.contract import Rc4Match, Rc4MatchInput, Rc4MatchPart
from app.modules.fpna.errors import InvalidTransitionError
from app.modules.fpna.models import (
    FpnaDepartmentScope,
    FpnaForecast,
    FpnaJob,
    FpnaMatchPart,
)
from app.modules.fpna.rc42 import TransferMixin
from app.modules.fpna.scope import scope_of
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Stored

Reason = Annotated[str, StringConstraints(min_length=3, max_length=1000, strip_whitespace=True)]


class Rc43(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Rc43MatchEdit(Rc43):
    expected_version: int = Field(ge=1)
    reason: Reason
    allocations: Annotated[list[Rc4MatchPart], Field(min_length=1)]


class Rc43ScopeInput(Rc43):
    user_id: uuid.UUID
    department_id: uuid.UUID
    project_id: uuid.UUID | None = None


class Rc43Scope(Rc43):
    id: uuid.UUID
    user_id: uuid.UUID
    department_id: uuid.UUID
    project_id: uuid.UUID | None


class Rc43ScopePage(Rc43):
    items: list[Rc43Scope]


class Rc43Department(Rc43):
    id: uuid.UUID
    name: str


class Rc43MyScope(Rc43):
    limited: bool
    all_departments_grant: bool
    departments: list[Rc43Department]
    note: str


class Rc43Version(Rc43):
    forecast_id: uuid.UUID
    kind: Literal["planning", "collections"]
    version_known: bool
    engine_version: str | None
    calculated_at: datetime
    as_of: date
    pinned: bool | None
    scenario_id: uuid.UUID | None
    source_fingerprint: str | None
    source_versions: dict[str, Any] | None
    assumptions: dict[str, Any] | None
    trigger: str | None
    parent_id: uuid.UUID | None
    note: str | None


class Rc43VersionPage(Rc43):
    items: list[Rc43Version]
    next_cursor: str | None


class Rc43Difference(Rc43):
    key: str
    left: str
    right: str


class Rc43Comparison(Rc43):
    kind: Literal["planning", "collections"]
    left: Rc43Version
    right: Rc43Version
    same_engine: bool | None
    same_cutoff: bool
    same_scenario: bool
    same_source_fingerprint: bool | None
    identical: bool
    differences: list[Rc43Difference]


class Rc43Recalculation(Rc43):
    queued: bool
    kind: Literal["planning", "collections"]
    parent_id: uuid.UUID
    as_of: date
    note: str


LEGACY = "Made before calculation versions were kept: the engine version is unknown."


class VersionMixin(TransferMixin):
    # --- bank matches that can be corrected -------------------------------------------------------

    async def rc43_update_match(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc43MatchEdit,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Match]:
            m = await self._match_row(caller, project_id, id, lock=True)
            if m.version != body.expected_version:
                raise StaleVersionError
            if m.status not in ("draft", "returned"):
                raise InvalidTransitionError(f"A {m.status} match cannot be corrected.")
            data = Rc4MatchInput(
                bank_row_id=m.bank_row_id, bank_version=m.bank_version, reason=body.reason,
                reversal_of=m.reversal_of, allocations=body.allocations,
            )  # fmt: skip
            await self._check_match(caller, project_id, data, self_id=m.id)
            old = list(
                await self.session.scalars(
                    select(FpnaMatchPart).where(FpnaMatchPart.match_id == m.id)
                )
            )
            for part in old:
                await self.session.delete(part)
            await self.session.flush()
            for p in body.allocations:
                self.session.add(
                    FpnaMatchPart(
                        organization_id=caller.organization_id, project_id=project_id, match_id=m.id,
                        cash_id=p.cash_id, cash_version=p.version, amount=calc.dec(p.amount),
                    )
                )  # fmt: skip
            before = calc.text(sum((x.amount for x in old), Decimal(0)))
            m.reason = body.reason
            m.version += 1
            await self.session.flush()
            self.audit(
                caller, project_id, "fpna_match", m.id, m.version, "corrected", body.reason,
                [("amount", before, calc.text(sum((calc.dec(p.amount) for p in body.allocations), Decimal(0))))],
            )  # fmt: skip
            return 200, await self.match_dto(caller, m)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.match.edit.{id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    # --- department scope -------------------------------------------------------------------------

    async def rc43_list_scopes(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, user_id: uuid.UUID | None
    ) -> Rc43ScopePage:
        await self.project(caller, project_id)
        stmt = select(FpnaDepartmentScope).where(
            FpnaDepartmentScope.organization_id == caller.organization_id
        )
        if user_id:
            stmt = stmt.where(FpnaDepartmentScope.user_id == user_id)
        rows = await self.session.scalars(
            stmt.order_by(FpnaDepartmentScope.user_id, FpnaDepartmentScope.created_at).limit(200)
        )
        return Rc43ScopePage(
            items=[
                Rc43Scope(id=r.id, user_id=r.user_id, department_id=r.department_id, project_id=r.project_id)
                for r in rows
            ]
        )  # fmt: skip

    async def rc43_create_scope(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc43ScopeInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)
        org = caller.organization_id

        async def work() -> tuple[int, Rc43Scope]:
            if not await self.session.scalar(
                text("SELECT 1 FROM users WHERE id = :u AND organization_id = :o"),
                {"u": body.user_id, "o": org},
            ):
                raise UnprocessableError("That person is not in this organization.")
            if not await self.session.scalar(
                text(
                    "SELECT 1 FROM departments WHERE id = :d AND organization_id = :o AND is_active"
                ),
                {"d": body.department_id, "o": org},
            ):
                raise UnprocessableError(
                    "That department is not an active department of this organization."
                )
            if body.project_id is not None and not await self.session.scalar(
                text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
                {"p": body.project_id, "o": org},
            ):
                raise UnprocessableError("That project is not in this organization.")
            dup = await self.session.scalar(
                select(FpnaDepartmentScope.id).where(
                    FpnaDepartmentScope.organization_id == org,
                    FpnaDepartmentScope.user_id == body.user_id,
                    FpnaDepartmentScope.department_id == body.department_id,
                    FpnaDepartmentScope.project_id.is_(None)
                    if body.project_id is None
                    else FpnaDepartmentScope.project_id == body.project_id,
                )
            )
            if dup is not None:
                raise ConflictError("That person already has that department on that project.")
            row = FpnaDepartmentScope(
                organization_id=org, user_id=body.user_id, department_id=body.department_id,
                project_id=body.project_id, created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(row)
            await self.session.flush()
            self.audit(
                caller, project_id, "fpna_department_scope", row.id, 1, "granted", None,
                [("department_id", None, str(body.department_id)), ("user_id", None, str(body.user_id))],
            )  # fmt: skip
            return 201, Rc43Scope(
                id=row.id,
                user_id=row.user_id,
                department_id=row.department_id,
                project_id=row.project_id,
            )

        return await self.idem.run(
            organization_id=org, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.scope.create", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc43_delete_scope(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc43Scope]:
            row = await self.session.scalar(
                select(FpnaDepartmentScope)
                .where(
                    FpnaDepartmentScope.id == id,
                    FpnaDepartmentScope.organization_id == caller.organization_id,
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("That scope is not found.")
            dto = Rc43Scope(
                id=row.id,
                user_id=row.user_id,
                department_id=row.department_id,
                project_id=row.project_id,
            )
            await self.session.delete(row)
            self.audit(
                caller,
                project_id,
                "fpna_department_scope",
                id,
                1,
                "revoked",
                None,
                [("department_id", str(dto.department_id), None)],
            )
            await self.session.flush()
            return 200, dto

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.scope.delete.{id}", key=key, payload={"id": str(id)}, work=work,
        )  # fmt: skip

    async def rc43_my_scope(self, caller: ModuleCaller, project_id: uuid.UUID) -> Rc43MyScope:
        await self.project(caller, project_id)
        allowed = await scope_of(self.session, caller, project_id)
        grant = caller.can("fpna_access:all_departments")
        if allowed is None:
            return Rc43MyScope(
                limited=False, all_departments_grant=grant, departments=[],
                note="All departments." if grant else "No department limit is set for you.",
            )  # fmt: skip
        names = []
        if allowed:
            rows = await self.session.execute(
                text(
                    "SELECT id, name FROM departments WHERE organization_id = :o AND id = ANY(CAST(:d AS uuid[])) ORDER BY name"
                ),
                {"o": caller.organization_id, "d": list(allowed)},
            )
            names = [Rc43Department(id=r.id, name=r.name) for r in rows]
        return Rc43MyScope(
            limited=True, all_departments_grant=False, departments=names,
            note="You see and prepare only these departments on this project.",
        )  # fmt: skip

    # --- forecast versions ------------------------------------------------------------------------

    async def _version_dto(self, kind: str, f: Any, v: ForecastVersion | None) -> Rc43Version:
        if v is not None:
            return Rc43Version(
                forecast_id=f.id, kind=kind,
                version_known=True, engine_version=v.engine_version, calculated_at=v.calculated_at,
                as_of=v.as_of, pinned=v.pinned, scenario_id=v.scenario_id,
                source_fingerprint=v.source_fingerprint, source_versions=v.source_versions,
                assumptions=v.assumptions, trigger=v.trigger, parent_id=v.parent_id, note=None,
            )  # fmt: skip
        as_of = date.fromisoformat(str(f.run["as_of"])) if kind == "planning" else f.as_of
        fingerprint = f.fingerprint if kind == "planning" else (f.summary or {}).get("fingerprint")
        return Rc43Version(
            forecast_id=f.id, kind=kind,
            version_known=False, engine_version=None,
            calculated_at=f.generated_at if kind == "planning" else f.computed_at, as_of=as_of, pinned=None,
            scenario_id=f.scenario_id, source_fingerprint=fingerprint, source_versions=None,
            assumptions=None, trigger=None, parent_id=None, note=LEGACY,
        )  # fmt: skip

    async def _snapshot(
        self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID
    ) -> tuple[str, Any, ForecastVersion | None]:
        org = caller.organization_id
        for kind, model in (("collections", CashflowForecast), ("planning", FpnaForecast)):
            f = await self.session.scalar(
                select(model).where(
                    model.id == fid, model.project_id == project_id, model.organization_id == org
                )
            )
            if f is not None:
                v = await self.session.scalar(
                    select(ForecastVersion).where(
                        ForecastVersion.kind == kind, ForecastVersion.forecast_id == fid
                    )
                )
                return kind, f, v
        raise NotFoundError("Forecast not found.")

    async def rc43_get_forecast_version(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc43Version:
        await self.project(caller, project_id)
        kind, f, v = await self._snapshot(caller, project_id, id)
        return await self._version_dto(kind, f, v)

    async def rc43_list_forecast_versions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        kind: str,
        cursor: str | None,
        limit: int,
    ) -> Rc43VersionPage:
        await self.project(caller, project_id)
        model: Any = CashflowForecast if kind == "collections" else FpnaForecast
        stamp = model.computed_at if kind == "collections" else model.generated_at
        stmt = select(model).where(
            model.project_id == project_id, model.organization_id == caller.organization_id
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, stamp, model.id, cursor, limit, newest_first=True)
            )
        )
        versions = {
            v.forecast_id: v
            for v in await self.session.scalars(
                select(ForecastVersion).where(
                    ForecastVersion.kind == kind,
                    ForecastVersion.forecast_id.in_([r.id for r in rows]),
                )
            )
        }
        last = rows[limit - 1] if len(rows) > limit else None
        from app.core.cursor import encode_cursor

        return Rc43VersionPage(
            items=[await self._version_dto(kind, r, versions.get(r.id)) for r in rows[:limit]],
            next_cursor=None if last is None else encode_cursor((last.computed_at if kind == "collections" else last.generated_at).isoformat(), last.id),
        )  # fmt: skip

    async def rc43_recalculate_forecast(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID, key: str
    ) -> Stored:
        """The same cutoff, scenario and settings worked out again as a new snapshot that follows this one."""
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc43Recalculation]:
            kind, f, _ = await self._snapshot(caller, project_id, id)
            if kind == "collections":
                from app.modules.forecast.interface import queue_forecast_job

                queued = await queue_forecast_job(
                    self.session,
                    f,
                    as_of=f.as_of,
                    trigger="recalculation",
                    requested_by=caller.context.actor_id,
                )
                as_of = f.as_of
            else:
                from app.modules.fpna.contract import Rc4Run

                run = Rc4Run.model_validate(f.run)
                params = run.model_dump(mode="json", exclude_none=True)
                coalesce = calc.digest([str(project_id), params])
                waiting = await self.session.scalar(
                    select(FpnaJob.id).where(
                        FpnaJob.project_id == project_id,
                        FpnaJob.coalesce_key == coalesce,
                        FpnaJob.state.in_(("queued", "running")),
                    )
                )
                queued = waiting is None
                if queued:
                    self.session.add(
                        FpnaJob(
                            organization_id=caller.organization_id, project_id=project_id, params=params,
                            coalesce_key=coalesce, requested_by=caller.context.actor_id,
                            trigger="recalculation", parent_id=f.id,
                        )
                    )  # fmt: skip
                as_of = run.as_of
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_forecast_job",
                f.id,
                1,
                "recalculation_asked",
                None,
                [("as_of", None, as_of.isoformat())],
            )
            return 202, Rc43Recalculation(
                queued=queued, kind=kind, parent_id=f.id, as_of=as_of,
                note="A new snapshot follows the worker's next pass; the original is never changed."
                if queued else "The same run is already waiting.",
            )  # fmt: skip

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.forecast.recalc.{id}", key=key, payload={"id": str(id)}, work=work,
        )  # fmt: skip

    async def _figures(self, kind: str, f: Any) -> dict[str, str]:
        out: dict[str, str] = {}
        if kind == "planning":
            for p in f.periods:
                for field in (
                    "opening",
                    "collected",
                    "other_in",
                    "financing_in",
                    "operating_out",
                    "investing_out",
                    "principal",
                    "interest",
                    "fees",
                    "closing",
                ):
                    out[f"{p['start']}:{field}"] = str(p[field])
        else:
            rows = await self.session.execute(
                text(
                    "SELECT to_char(date_trunc('month', coalesce(expected_on, contract_due_on, actual_on)), 'YYYY-MM') AS m,"
                    " stage, sum(amount) AS total FROM forecast_entries WHERE forecast_id = :f AND direction = 'in'"
                    " AND coalesce(expected_on, contract_due_on, actual_on) IS NOT NULL GROUP BY 1, 2"
                ),
                {"f": f.id},
            )
            for r in rows:
                out[f"{r.m}:{r.stage}"] = calc.text(Decimal(r.total))
        return out

    async def rc43_compare_forecasts(
        self, caller: ModuleCaller, project_id: uuid.UUID, left: uuid.UUID, right: uuid.UUID
    ) -> Rc43Comparison:
        await self.project(caller, project_id)
        kl, fl, vl = await self._snapshot(caller, project_id, left)
        kr, fr, vr = await self._snapshot(caller, project_id, right)
        if kl != kr:
            raise UnprocessableError("Compare two forecasts of the same kind.")
        a, b = await self._version_dto(kl, fl, vl), await self._version_dto(kr, fr, vr)
        la, lb = await self._figures(kl, fl), await self._figures(kr, fr)
        diffs = [
            Rc43Difference(key=k, left=la.get(k, "-"), right=lb.get(k, "-"))
            for k in sorted(la.keys() | lb.keys())
            if la.get(k) != lb.get(k)
        ]
        same_engine = (
            a.engine_version == b.engine_version if a.version_known and b.version_known else None
        )
        return Rc43Comparison(
            kind=kl,
            left=a, right=b, same_engine=same_engine, same_cutoff=a.as_of == b.as_of,
            same_scenario=a.scenario_id == b.scenario_id,
            same_source_fingerprint=a.source_fingerprint == b.source_fingerprint
            if a.source_fingerprint and b.source_fingerprint else None,
            identical=not diffs, differences=diffs,
        )  # fmt: skip


__all__ = ["ForbiddenError", "VersionMixin"]
