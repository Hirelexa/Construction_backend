"""Response models of the global search (docs/SEARCH.md). There is no request body: the query
parameters are checked in the router."""

import uuid
from typing import Literal

from pydantic import BaseModel

GroupKind = Literal["leads", "opportunities", "buyers", "bookings", "units", "partners", "invoices"]


class SearchItem(BaseModel):
    id: uuid.UUID  # the entity's own id (a buyer is a customer id)
    title: str
    detail: str | None
    project_id: uuid.UUID | None  # None for buyers and partners, which belong to the organization


class SearchGroup(BaseModel):
    kind: GroupKind
    label: str
    items: list[SearchItem]


class SearchResponse(BaseModel):
    query: str  # the text searched, trimmed
    groups: list[SearchGroup]  # only groups with at least one item, in a fixed order
