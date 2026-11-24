"""The one row type every module's ``search_*`` interface function returns.

It imports nothing from any module, so the modules can depend on it without a cycle.
"""

import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class SearchHit:
    id: uuid.UUID
    title: str
    detail: str | None
    project_id: uuid.UUID | None  # None for things that belong to the whole organization
