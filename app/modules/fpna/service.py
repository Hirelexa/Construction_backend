"""The financial planning service: one facade over the domain services, one method per operation."""

from app.modules.fpna.rc41 import SetupMixin


class Rc4Service(SetupMixin):
    """Budgets, movements, revenue, cash, company debt, bank matching, forecasts, insights, close,
    approvals, audit and exports. See the mixins for the rules of each part."""
