"""Imports every module's models so ``Base.metadata`` is complete (used by Alembic).

Add one import per new module that defines tables.
"""

from app.db.base import Base
from app.modules.projects import models as projects_models

__all__ = ["Base", "projects_models"]
