"""The financial planning service: one facade over the domain services, one method per operation."""

from app.modules.fpna.rc42 import TransferMixin


class Rc4Service(TransferMixin):
    """Budgets, movements, revenue, cash, company debt, bank matching, forecasts, insights, close,
    approvals, audit and exports. See the mixins for the rules of each part."""
