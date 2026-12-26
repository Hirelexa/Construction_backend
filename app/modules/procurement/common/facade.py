"""The router's one dependency: the domain services of this request, sharing one session.

Importing the domain services here also completes the shared registry (kinds, lookups, policy
resolver, approval appliers) before the first request is served.
"""

from functools import cached_property
from importlib import import_module
from typing import Annotated, Any

from fastapi import Depends, Request

from app.api.deps import SessionDep
from app.core.files import FileStorage
from app.core.storage import document_storage
from app.modules.procurement.common import consumers as _consumers  # noqa: F401  (outbox handlers)
from app.modules.procurement.common.errors import DependencyUnavailableError
from app.modules.procurement.common.registry import domain_present
from app.modules.procurement.common.service import CommonService
from app.modules.procurement.orders.service import OrdersService
from app.modules.procurement.sourcing.service import SourcingService


class Procurement:
    def __init__(self, session: SessionDep, request: Request) -> None:
        self.session = session
        self.request = request

    @cached_property
    def storage(self) -> FileStorage:
        return document_storage(self.request.app.state.settings)

    @cached_property
    def common(self) -> CommonService:
        return CommonService(self.session, self.storage)

    @cached_property
    def sourcing(self) -> SourcingService:
        return SourcingService(self.session)

    @cached_property
    def orders(self) -> OrdersService:
        return OrdersService(self.session)

    @cached_property
    def payables(self) -> Any:
        if not domain_present("payables"):
            return Unavailable("Supplier invoices, payments and settlements (payables)")
        return import_module("app.modules.procurement.payables.service").PayablesService(
            self.session
        )

    @cached_property
    def insight(self) -> Any:
        if not domain_present("insight"):
            return Unavailable(
                "Approvals queue, exceptions, obligations, audit and reports (insight)"
            )
        return import_module("app.modules.procurement.insight.service").InsightService(
            self.session, self.storage
        )


class Unavailable:
    """A domain that is not part of this build: every operation it owns answers 503."""

    def __init__(self, what: str) -> None:
        self.what = what

    def __getattr__(self, name: str) -> Any:
        async def refuse(*_: Any, **__: Any) -> Any:
            raise DependencyUnavailableError(f"{self.what} is not available in this build yet.")

        return refuse


Svc = Annotated[Procurement, Depends(Procurement)]
