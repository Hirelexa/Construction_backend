"""Imports every module's models so ``Base.metadata`` is complete (used by Alembic).

Add one import per new module that defines tables.
"""

from app.core import rate_limit as rate_limit_models
from app.db.base import Base
from app.modules.auth import models as auth_models
from app.modules.automations import models as automations_models
from app.modules.automations import outbox as automations_outbox
from app.modules.finance import models as finance_models
from app.modules.finance import rcv_models as finance_rcv_models
from app.modules.forecast import models as forecast_models
from app.modules.foundation import models as foundation_models
from app.modules.fpna import models as fpna_models
from app.modules.hrms import billing_models as hrms_billing_models
from app.modules.hrms import clearance_models as hrms_clearance_models
from app.modules.hrms import labour_safety_models as hrms_labour_safety_models
from app.modules.hrms import manpower_models as hrms_manpower_models
from app.modules.hrms import models as hrms_models
from app.modules.hrms import ops_models as hrms_ops_models
from app.modules.hrms import progress_models as hrms_progress_models
from app.modules.hrms import site_models as hrms_site_models
from app.modules.hrms import workforce_models as hrms_workforce_models
from app.modules.inventory import milestone_models as inventory_milestone_models
from app.modules.inventory import models as inventory_models
from app.modules.inventory import planning_models as inventory_planning_models
from app.modules.leads import models as leads_models
from app.modules.marketing import models as marketing_models
from app.modules.marketing import plan_models as marketing_plan_models
from app.modules.notifications import models as notifications_models
from app.modules.outreach import models as outreach_models
from app.modules.owners import models as owners_models
from app.modules.partners import models as partners_models
from app.modules.planhub import models as planhub_models
from app.modules.planning import models as planning_models
from app.modules.preferences import models as preferences_models
from app.modules.procurement.common import models as procurement_common_models
from app.modules.procurement.orders import models as procurement_orders_models
from app.modules.procurement.sourcing import models as procurement_sourcing_models
from app.modules.projects import models as projects_models
from app.modules.readiness import models as readiness_models
from app.modules.sales import models as sales_models
from app.modules.sales import plan_models as sales_plan_models
from app.modules.voice import models as voice_models
from app.modules.workflows import models as workflows_models

__all__ = [
    "Base",
    "auth_models",
    "automations_models",
    "automations_outbox",
    "finance_models",
    "finance_rcv_models",
    "forecast_models",
    "foundation_models",
    "fpna_models",
    "hrms_billing_models",
    "hrms_clearance_models",
    "hrms_labour_safety_models",
    "hrms_manpower_models",
    "hrms_models",
    "hrms_ops_models",
    "hrms_progress_models",
    "hrms_site_models",
    "hrms_workforce_models",
    "inventory_milestone_models",
    "inventory_models",
    "inventory_planning_models",
    "leads_models",
    "marketing_models",
    "marketing_plan_models",
    "notifications_models",
    "outreach_models",
    "owners_models",
    "partners_models",
    "planhub_models",
    "planning_models",
    "preferences_models",
    "procurement_common_models",
    "procurement_orders_models",
    "procurement_sourcing_models",
    "projects_models",
    "rate_limit_models",
    "readiness_models",
    "sales_models",
    "sales_plan_models",
    "voice_models",
    "workflows_models",
]
