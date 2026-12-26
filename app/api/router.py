"""Versioned API router. Register each module's router here."""

from fastapi import APIRouter

from app.modules.analytics.router import router as analytics_router
from app.modules.auth.access_router import router as access_router
from app.modules.auth.admin_router import router as admin_router
from app.modules.auth.flows_router import router as auth_flows_router
from app.modules.auth.logo_router import router as logo_router
from app.modules.auth.router import router as auth_router
from app.modules.automations.router import router as automations_router
from app.modules.finance.rc3_router import router as finance_rc3_router
from app.modules.finance.rcv_router import router as finance_rcv_router
from app.modules.finance.rcv_supplement_router import router as finance_supplement_router
from app.modules.finance.router import router as finance_router
from app.modules.forecast.router import rc3_router as forecast_rc3_router
from app.modules.forecast.router import router as forecast_router
from app.modules.foundation.router import router as foundation_router
from app.modules.fpna.rc41_router import router as rc41_router
from app.modules.fpna.rc42_router import router as rc42_router
from app.modules.fpna.rc43_router import router as rc43_router
from app.modules.fpna.rc432_router import router as rc432_router
from app.modules.fpna.router import router as fpna_router
from app.modules.hrms.billing_router import router as hrms_billing_router
from app.modules.hrms.clearance_router import router as hrms_clearance_router
from app.modules.hrms.contractor_workspace_router import router as hrms_contractor_router
from app.modules.hrms.corrections_router import router as hrms_corrections_router
from app.modules.hrms.labour_safety_router import router as hrms_ops_router
from app.modules.hrms.manpower_router import router as hrms_manpower_router
from app.modules.hrms.progress_router import router as hrms_progress_router
from app.modules.hrms.router import device_router as hrms_device_router
from app.modules.hrms.router import router as hrms_router
from app.modules.hrms.site_portal_router import router as hrms_site_portal_router
from app.modules.hrms.site_router import router as hrms_site_router
from app.modules.hrms.workforce_router import router as hrms_workforce_router
from app.modules.inventory.router import router as inventory_router
from app.modules.leads.audiences_router import router as audiences_router
from app.modules.leads.campaigns_router import router as campaigns_router
from app.modules.leads.intake_router import router as intake_router
from app.modules.leads.router import org_leads_router
from app.modules.leads.router import org_router as lead_sources_router
from app.modules.leads.router import router as leads_router
from app.modules.leads.scoring_router import router as scoring_router
from app.modules.marketing.plan_router import router as marketing_plan_router
from app.modules.marketing.router import router as marketing_router
from app.modules.notifications.router import router as notifications_router
from app.modules.outreach.router import router as outreach_router
from app.modules.owners.router import router as owners_router
from app.modules.partners.portal_router import router as partner_portal_router
from app.modules.partners.router import router as partners_router
from app.modules.planhub.router import router as planhub_router
from app.modules.planning.router import router as planning_router
from app.modules.preferences.router import router as preferences_router
from app.modules.procurement.router import router as procurement_router
from app.modules.projects.router import router as projects_router
from app.modules.readiness.router import router as readiness_router
from app.modules.sales.plan_rc3_router import router as sales_plan_rc3_router
from app.modules.sales.plan_router import router as sales_plan_router
from app.modules.sales.router import router as sales_router
from app.modules.search.router import router as search_router
from app.modules.voice.router import router as voice_router
from app.modules.workflows.router import router as workflows_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth_router)
api_router.include_router(auth_flows_router)
api_router.include_router(admin_router)
api_router.include_router(logo_router)
api_router.include_router(access_router)
api_router.include_router(projects_router)
api_router.include_router(foundation_router)
api_router.include_router(workflows_router)
api_router.include_router(readiness_router)
api_router.include_router(inventory_router)
api_router.include_router(planning_router)
api_router.include_router(planhub_router)
api_router.include_router(finance_router)
api_router.include_router(finance_rcv_router)
api_router.include_router(finance_supplement_router)
api_router.include_router(finance_rc3_router)
api_router.include_router(forecast_router)
api_router.include_router(forecast_rc3_router)
api_router.include_router(fpna_router)
api_router.include_router(rc41_router)
api_router.include_router(rc42_router)
api_router.include_router(rc43_router)
api_router.include_router(rc432_router)
api_router.include_router(procurement_router)
api_router.include_router(lead_sources_router)
api_router.include_router(org_leads_router)
api_router.include_router(leads_router)
api_router.include_router(intake_router)
api_router.include_router(audiences_router)
api_router.include_router(campaigns_router)
api_router.include_router(scoring_router)
api_router.include_router(sales_router)
api_router.include_router(sales_plan_router)
api_router.include_router(sales_plan_rc3_router)
api_router.include_router(marketing_router)
api_router.include_router(marketing_plan_router)
api_router.include_router(analytics_router)
api_router.include_router(owners_router)
api_router.include_router(partners_router)
api_router.include_router(partner_portal_router)
api_router.include_router(notifications_router)
api_router.include_router(preferences_router)
api_router.include_router(search_router)
api_router.include_router(voice_router)
api_router.include_router(outreach_router)
api_router.include_router(automations_router)
api_router.include_router(hrms_router)
api_router.include_router(hrms_device_router)
api_router.include_router(hrms_ops_router)
api_router.include_router(hrms_workforce_router)
api_router.include_router(hrms_manpower_router)
api_router.include_router(hrms_site_router)
api_router.include_router(hrms_site_portal_router)
api_router.include_router(hrms_progress_router)
api_router.include_router(hrms_contractor_router)
api_router.include_router(hrms_corrections_router)
api_router.include_router(hrms_billing_router)
api_router.include_router(hrms_clearance_router)
