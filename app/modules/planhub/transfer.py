# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Workbook import and exports for planning.

Import reads a scanned workbook with the column mapping the person chose, checks every row, shows
what would be accepted and what not, and only on confirmation creates **drafts**. A formula is never
run (the value saved in the file is read) and summary rows are not transactions. An export is built
from what the caller may already see, with every cell written as plain data.
"""

import hashlib
import json
import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.config import Settings
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.files import FileStorage, new_key
from app.core.tables import XLSX_TYPE, Table, to_pdf, to_xlsx
from app.core.xlsx import read_rows
from app.modules.auth.dependencies import ModuleCaller
from app.modules.finance.interface import (
    check_collection_rows,
    create_collection_followups,
    finance_table,
)
from app.modules.forecast.interface import forecast_table
from app.modules.marketing.interface import (
    check_marketing_draft,
    create_draft_marketing_plan,
    marketing_plan_table,
)
from app.modules.planhub import transfer_kinds as tk
from app.modules.planhub.audit import add_audit
from app.modules.planhub.files import claim_file
from app.modules.planhub.idempotency import Idempotency, Stored
from app.modules.planhub.models import PlanningFile, PlanningImport
from app.modules.planhub.settings import load_settings
from app.modules.planhub.support import project_today, require_project
from app.modules.sales.interface import (
    create_draft_plan,
    plan_conflicts,
    plan_for_month,
    sales_plan_table,
)

MAX_ROWS = 2000
SALES_FIELDS = {
    "month": True,
    "tower": True,
    "area_per_unit_sqft": True,
    "rate_per_sqft": True,
    "quantity": False,
    "premium_per_unit": False,
    "discount_per_unit": False,
    "payment_plan": False,
}
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
SUMMARY = re.compile(r"^(grand\s+)?(total|sum|subtotal|average|avg)\b", re.IGNORECASE)
EXPORT_PERMISSION = {
    "sales": "sales_planning:view",
    "variance": "sales_planning:view",
    "marketing": "marketing_planning:view",
    "collections": "collections:view",
    "ageing": "collections:view",
    "statement": "finance:view",
    "cashflow": "forecast:view",
}


def _month_index(label: str) -> int | None:
    key = label.strip().lower()[:3]
    return MONTHS.index(key) + 1 if key in MONTHS else None


def _decimal(raw: str) -> Decimal:
    value = Decimal(raw.replace(",", "").strip())
    if not value.is_finite():
        raise InvalidOperation
    return value


def _issue(
    code: str, message: str, severity: str = "blocking", field: str | None = None
) -> c.Issue:
    return c.Issue(code=code, message=message, severity=severity, field=field)


class TransferService:
    def __init__(self, session: AsyncSession, settings: Settings, storage: FileStorage) -> None:
        self.session = session
        self.settings = settings
        self.storage = storage
        self.idem = Idempotency(session)

    # --- import -----------------------------------------------------------------------------

    async def _file(
        self, org: uuid.UUID, project_id: uuid.UUID, document_id: uuid.UUID
    ) -> PlanningFile:
        row = await self.session.scalar(
            select(PlanningFile).where(
                PlanningFile.id == document_id,
                PlanningFile.organization_id == org,
                PlanningFile.project_id == project_id,
            )
        )
        if row is None or row.purpose != "import_xlsx":
            raise UnprocessableError("That file is not an import workbook of this project.")
        if row.scan_status != "clean":
            raise ConflictError("The file has not passed the virus scan yet.")
        return row

    async def preview_import(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.ImportInput, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.ImportPreview]:
            file = await self._file(org, project_id, body.document_id)
            raw = b"".join([chunk async for chunk in self.storage.stream(file.storage_key)])
            if body.kind != "sales":
                return await self._preview_other(caller, project_id, body, file, raw)
            rows, errors = self._read_sales(raw, body)
            towers = {
                self._tower_key(r.name): r.id
                for r in await self.session.execute(
                    text(
                        "SELECT id, name FROM towers WHERE project_id = :p AND organization_id = :o"
                    ),
                    {"p": project_id, "o": org},
                )
            }
            plans = {
                r.name.strip().lower(): r.id
                for r in await self.session.execute(
                    text(
                        "SELECT id, name FROM payment_plans WHERE project_id = :p AND organization_id = :o"
                        " AND is_active"
                    ),
                    {"p": project_id, "o": org},
                )
            }
            # A plan that belongs to one tower is that tower's plan (a tower has at most one active).
            tower_plans: dict[uuid.UUID, uuid.UUID] = {
                r.tower_id: r.id
                for r in await self.session.execute(
                    text(
                        "SELECT id, tower_id FROM payment_plans WHERE project_id = :p"
                        " AND organization_id = :o AND is_active AND tower_id IS NOT NULL"
                    ),
                    {"p": project_id, "o": org},
                )
            }
            settings = await load_settings(self.session, org, project_id)
            default_plan = settings.default_plan_id or await self.session.scalar(
                text(
                    "SELECT id FROM payment_plans WHERE project_id = :p AND organization_id = :o"
                    " AND is_default AND is_active"
                ),
                {"p": project_id, "o": org},
            )
            accepted: list[dict[str, Any]] = []
            for row in rows:
                tower = towers.get(self._tower_key(row["tower"]))
                if tower is None:
                    errors.append(
                        c.PlanningImportRowIssue(
                            row=row["row"],
                            issue=_issue(
                                "tower_unknown",
                                f"No tower is called '{row['tower']}'.",
                                field="tower",
                            ),
                        )
                    )
                    continue
                if row.get("payment_plan"):  # the sheet names a plan: that is the one
                    plan_id = plans.get(row["payment_plan"].lower())
                else:  # else the tower's own plan, else the project's default
                    plan_id = tower_plans.get(tower, default_plan)
                if plan_id is None:
                    errors.append(
                        c.PlanningImportRowIssue(
                            row=row["row"],
                            issue=_issue(
                                "payment_plan_missing",
                                "Name a payment plan or set a default one.",
                                field="payment_plan",
                            ),
                        )
                    )
                    continue
                accepted.append({**row, "tower_id": str(tower), "payment_plan_id": str(plan_id)})
            seen: set[tuple[str, str]] = set()
            for row in list(accepted):
                ident = (row["tower_id"], row["month"])
                # A repeated tower and month in one file is the same line twice, not two plans.
                if ident in seen:
                    accepted.remove(row)
                    errors.append(
                        c.PlanningImportRowIssue(
                            row=row["row"],
                            issue=_issue(
                                "duplicate_row", "This tower and month already appear above."
                            ),
                        )
                    )
                seen.add(ident)
            if accepted:
                for found in await plan_conflicts(
                    self.session,
                    caller,
                    project_id,
                    self._draft(
                        caller, body.first_month, accepted, file.file_name, settings.currency
                    ),
                ):
                    errors.append(
                        c.PlanningImportRowIssue(row=int(accepted[0]["row"]), issue=found)
                    )
            rejected = len({e.row for e in errors})
            totals = None
            if accepted:
                units = sum(int(r["quantity"]) for r in accepted)
                area = sum((Decimal(r["area"]) * int(r["quantity"]) for r in accepted), Decimal(0))
                value = sum(
                    (
                        (
                            Decimal(r["area"]) * Decimal(r["rate"])
                            + Decimal(r["premium"])
                            - Decimal(r["discount"])
                        )
                        * int(r["quantity"])
                        for r in accepted
                    ),
                    Decimal(0),
                )
                totals = c.PlanTotals(
                    units=units, area_sqft=area, sales_value=value.quantize(Decimal("0.01"))
                )
            digest = hashlib.sha256(
                json.dumps(
                    [
                        file.sha256,
                        body.kind,
                        body.first_month.isoformat(),
                        accepted,
                        [e.model_dump(mode="json") for e in errors],
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            record = PlanningImport(
                organization_id=org,
                project_id=project_id,
                document_id=file.id,
                kind=body.kind,
                first_month=body.first_month,
                source_digest=digest,
                rows=accepted,
                errors=[e.model_dump(mode="json") for e in errors],
                created_by=caller.context.actor_id,
            )
            self.session.add(record)
            await self.session.flush()
            return 200, c.ImportPreview(
                preview_id=record.id,
                source_digest=digest,
                accepted_rows=len(accepted),
                rejected_rows=rejected,
                errors=errors,
                totals=totals,
            )

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="planning_import.preview",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _preview_other(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: c.ImportInput,
        file: PlanningFile,
        raw: bytes,
    ) -> tuple[int, c.ImportPreview]:
        """Marketing and collection workbooks: the same preview record, a different reader."""
        org = caller.organization_id
        accepted: list[dict[str, Any]]
        if body.kind == "marketing":
            parsed, errors = tk.read_marketing(raw, body)
            plan = await plan_for_month(self.session, org, project_id, body.first_month)
            if plan is None:
                errors.append(
                    tk._issue(
                        1,
                        "sales_plan_missing",
                        "No sales plan covers that month; create one first.",
                    )
                )
            draft = None
            if plan is not None and not errors:
                draft, more = await tk.marketing_draft(
                    self.session, org, parsed, plan, body.first_month
                )
                errors.extend(more)
            accepted = []
            if draft is not None and not errors:
                funnel = await check_marketing_draft(
                    self.session, org, project_id, c.MarketingDraft.model_validate(draft)
                )
                errors.extend(
                    c.PlanningImportRowIssue(row=1, issue=w)
                    for w in funnel.warnings
                    if w.severity == "blocking"
                )
                if not errors:
                    accepted = [draft]
        else:
            rows, errors = tk.read_receivables(raw, body)
            accepted, more_errors = await check_collection_rows(
                self.session, org, project_id, caller.context.actor_id, rows
            )
            errors.extend(more_errors)
        rejected = len({e.row for e in errors})
        digest = hashlib.sha256(
            json.dumps(
                [file.sha256, body.kind, body.first_month.isoformat(), accepted,
                 [e.model_dump(mode="json") for e in errors]],
                sort_keys=True,
            ).encode()
        ).hexdigest()  # fmt: skip
        record = PlanningImport(
            organization_id=org, project_id=project_id, document_id=file.id, kind=body.kind,
            first_month=body.first_month, source_digest=digest, rows=accepted,
            errors=[e.model_dump(mode="json") for e in errors], created_by=caller.context.actor_id,
        )  # fmt: skip
        self.session.add(record)
        await self.session.flush()
        return 200, c.ImportPreview(
            preview_id=record.id, source_digest=digest, accepted_rows=len(accepted),
            rejected_rows=rejected, errors=errors, totals=None,
        )  # fmt: skip

    @staticmethod
    def _draft(
        caller: ModuleCaller, first: date, rows: list[dict[str, Any]], file_name: str, currency: str
    ) -> c.PlanDraft:
        from datetime import timedelta

        months = sorted({date.fromisoformat(r["month"]) for r in rows})
        last = months[-1]
        end = date(last.year + last.month // 12, last.month % 12 + 1, 1)
        return c.PlanDraft(
            name=f"Imported: {file_name}"[:160],
            date_from=first,
            date_to=end - timedelta(days=1),
            currency=currency,
            owner_id=caller.context.actor_id,
            method="tower",
            lines=[
                c.LineDraft(
                    month=date.fromisoformat(r["month"]),
                    tower_id=uuid.UUID(r["tower_id"]),
                    quantity=int(r["quantity"]),
                    area_per_unit_sqft=Decimal(r["area"]),
                    rate_per_sqft=Decimal(r["rate"]),
                    premium_per_unit=Decimal(r["premium"]),
                    discount_per_unit=Decimal(r["discount"]),
                    payment_plan_id=uuid.UUID(r["payment_plan_id"]),
                )
                for r in rows
            ],
        )

    @staticmethod
    def _tower_key(name: str) -> str:
        return re.sub(r"^tower[\s\-_]*", "", name.strip(), flags=re.IGNORECASE).lower()

    def _read_sales(
        self, raw: bytes, body: c.ImportInput
    ) -> tuple[list[dict[str, Any]], list[c.PlanningImportRowIssue]]:
        fields: dict[str, str] = {}
        for binding in body.columns:
            if binding.field not in SALES_FIELDS:
                raise UnprocessableError(f"'{binding.field}' is not a field of a sales plan.")
            if binding.field in fields:
                raise UnprocessableError(f"'{binding.field}' is mapped to two columns.")
            fields[binding.field] = binding.column.strip()
        for need, required in SALES_FIELDS.items():
            if required and need not in fields:
                raise UnprocessableError(f"Map a column to '{need}'.")
        sheet = read_rows(raw, max_rows=MAX_ROWS + 50)
        header_at, index = self._find_header(sheet, fields)
        errors: list[c.PlanningImportRowIssue] = []
        rows: list[dict[str, Any]] = []
        year, last_month = body.first_month.year, 0
        month_label = ""
        for number, cells in sheet:
            if number <= header_at:
                continue
            tower = self._cell(cells, index["tower"])
            if index["month"] is not None:
                label = self._cell(cells, index["month"])
                if label:
                    month_label = label
            if not tower or SUMMARY.match(tower) or SUMMARY.match(month_label or ""):
                continue  # a summary or control row is not a sale
            m = _month_index(month_label)
            if m is None:
                errors.append(
                    c.PlanningImportRowIssue(
                        row=number,
                        issue=_issue(
                            "month_unreadable", f"'{month_label}' is not a month.", field="month"
                        ),
                    )
                )
                continue
            if m < last_month:
                year += 1  # the sheet runs past December into the next year
            last_month = m
            parsed: dict[str, Any] = {
                "row": number,
                "tower": tower,
                "month": date(year, m, 1).isoformat(),
                "payment_plan": self._cell(cells, index.get("payment_plan")),
            }
            bad = False
            for name, default in (
                ("area_per_unit_sqft", None),
                ("rate_per_sqft", None),
                ("quantity", "1"),
                ("premium_per_unit", "0"),
                ("discount_per_unit", "0"),
            ):
                raw_value = self._cell(cells, index.get(name)) or default
                try:
                    if raw_value is None:
                        raise InvalidOperation
                    value = _decimal(raw_value)
                    if value < 0 or (
                        name in ("area_per_unit_sqft", "rate_per_sqft") and value == 0
                    ):
                        raise InvalidOperation
                    if (name == "quantity" and value != value.to_integral()) or (
                        name == "quantity" and value < 1
                    ):
                        raise InvalidOperation
                except (InvalidOperation, ValueError):
                    errors.append(
                        c.PlanningImportRowIssue(
                            row=number,
                            issue=_issue(
                                "number_invalid",
                                f"'{raw_value}' is not a valid amount here.",
                                field=name,
                            ),
                        )
                    )
                    bad = True
                    continue
                short = {"area_per_unit_sqft": "area", "rate_per_sqft": "rate", "quantity": "quantity",
                         "premium_per_unit": "premium", "discount_per_unit": "discount"}[name]  # fmt: skip
                parsed[short] = str(int(value) if name == "quantity" else value)
            if not bad:
                rows.append(parsed)
        if not rows and not errors:
            raise UnprocessableError("No sales rows were found under the mapped columns.")
        if len(rows) + len(errors) > MAX_ROWS:
            raise UnprocessableError(f"The file has more than {MAX_ROWS} rows.")
        return rows, errors

    @staticmethod
    def _cell(cells: list[str], index: int | None) -> str:
        if index is None or index >= len(cells):
            return ""
        return cells[index].strip()

    @staticmethod
    def _find_header(
        sheet: list[tuple[int, list[str]]], fields: dict[str, str]
    ) -> tuple[int, dict[str, int | None]]:
        """The header row is the first that names every mapped column (by its text). A column given
        as a letter (A, B ...) is that column of the sheet, for a column with no heading."""
        letters = {k: v for k, v in fields.items() if re.fullmatch(r"[A-Za-z]{1,2}", v)}
        named = {k: v.lower() for k, v in fields.items() if k not in letters}
        for number, cells in sheet:
            lowered = [x.strip().lower() for x in cells]
            if all(name in lowered for name in named.values()):
                index: dict[str, int | None] = {k: lowered.index(v) for k, v in named.items()}
                for k, letter in letters.items():
                    n = 0
                    for ch in letter.upper():
                        n = n * 26 + ord(ch) - 64
                    index[k] = n - 1
                for optional in SALES_FIELDS:
                    index.setdefault(optional, None)
                return number, index
        raise UnprocessableError("The mapped column names were not found together in any row.")

    async def confirm_import(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.BatchCreate, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.ImportResult]:
            rec = await self.session.scalar(
                select(PlanningImport)
                .where(
                    PlanningImport.id == body.preview_id,
                    PlanningImport.organization_id == org,
                    PlanningImport.project_id == project_id,
                )
                .with_for_update()
            )
            if rec is None:
                raise NotFoundError("Preview not found.")
            if rec.source_digest != body.source_digest:
                raise ConflictError("The preview changed. Preview the file again.")
            if rec.confirmed_at is not None and rec.result is not None:
                return 201, c.ImportResult.model_validate(rec.result)
            if rec.errors:
                raise UnprocessableError(
                    "Fix the rows with problems in the file and preview it again."
                )
            file = await self._file(org, project_id, rec.document_id)
            await claim_file(
                self.session, org, project_id, file.id, ("import_xlsx",),
                resource_type="planning_import", resource_id=rec.id,
            )  # fmt: skip
            if rec.kind == "marketing":
                made = await create_draft_marketing_plan(
                    self.session, caller, project_id, c.MarketingDraft.model_validate(rec.rows[0])
                )
                result = c.ImportResult(draft_ids=[made.id], issues=[])
            elif rec.kind == "receivables":
                ids = await create_collection_followups(self.session, caller, project_id, rec.rows)
                result = c.ImportResult(draft_ids=ids, issues=[])
            else:
                settings = await load_settings(self.session, org, project_id)
                draft = self._draft(
                    caller, rec.first_month, rec.rows, file.file_name, settings.currency
                )
                plan = await create_draft_plan(self.session, caller, project_id, draft)
                result = c.ImportResult(draft_ids=[plan.id], issues=[])
            rec.confirmed_at = _now()
            rec.result = result.model_dump(mode="json")
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="planning_import",
                source_id=rec.id,
                source_version=1,
                action="confirmed",
                detail={"rows": len(rec.rows), "kind": rec.kind},
            )
            return 201, result

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="planning_import.confirm",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    # --- export -----------------------------------------------------------------------------

    async def export(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.ExportInput, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Document]:
            if not caller.can(EXPORT_PERMISSION[body.kind]):
                raise ForbiddenError
            if body.date_from > body.date_to:
                raise UnprocessableError("date_to is before date_from.")
            table = await self._table(caller, project_id, body)
            raw = to_xlsx(table) if body.format == "xlsx" else to_pdf(table)
            media = XLSX_TYPE if body.format == "xlsx" else "application/pdf"
            digest = hashlib.sha256(raw).hexdigest()
            existing = await self.session.scalar(
                select(PlanningFile).where(
                    PlanningFile.project_id == project_id,
                    PlanningFile.organization_id == org,
                    PlanningFile.purpose == "export",
                    PlanningFile.sha256 == digest,
                )
            )
            if existing is None:
                storage_key = new_key(org)
                await self.storage.put(storage_key, raw)
                existing = PlanningFile(
                    organization_id=org,
                    project_id=project_id,
                    purpose="export",
                    file_name=f"{body.kind}-{body.date_from}-{body.date_to}.{body.format}",
                    media_type=media,
                    size_bytes=len(raw),
                    sha256=digest,
                    storage_key=storage_key,
                    scan_status="clean",  # made by this system from its own records
                    uploaded_by=caller.context.actor_id,
                )
                self.session.add(existing)
                await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="planning_export",
                source_id=existing.id,
                source_version=1,
                action="exported",
                detail={"kind": body.kind, "format": body.format},
            )
            return 201, c.Document(
                document_id=existing.id,
                file_name=existing.file_name,
                media_type=existing.media_type,
            )

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="planning_export.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _table(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.ExportInput
    ) -> Table:
        s = self.session
        if body.kind in ("sales", "variance"):
            table = await sales_plan_table(
                s, caller, project_id, body.source_id, body.kind, body.tower_id
            )
        elif body.kind == "marketing":
            table = await marketing_plan_table(
                s, caller, project_id, body.source_id, body.channel_id
            )
        elif body.kind in ("collections", "cashflow"):
            table = await forecast_table(
                s,
                caller,
                project_id,
                body.kind,
                body.source_id,
                body.date_from,
                body.date_to,
                body.tower_id,
            )
        else:
            today = await project_today(s, caller.organization_id, project_id)
            table = await finance_table(
                s, caller, self.settings, project_id, body.kind, body.source_id,
                min(body.date_to, today) if body.kind == "statement" else body.date_to, body.tower_id,
            )  # fmt: skip
        assert isinstance(table, Table)  # noqa: S101
        return table


def _now() -> Any:
    from datetime import UTC, datetime

    return datetime.now(UTC)
