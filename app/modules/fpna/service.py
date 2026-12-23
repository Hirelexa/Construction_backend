"""The financial planning service: one facade over the domain services, one method per operation."""

from app.modules.fpna.automation import AutomationMixin


class Rc4Service(AutomationMixin):
from app.modules.fpna.rc43 import VersionMixin


class Rc4Service(VersionMixin):
    """Budgets, movements, revenue, cash, company debt, bank matching, forecasts, insights, close,
    approvals, audit and exports. See the mixins for the rules of each part."""
