# Route-by-route map: old resources to the 68 RC2 operations

Every row is served by this branch and checked against the RC2 design file by `tests/test_planning_contract.py` (method, path, operationId, parameters, bodies, success schemas, bearer security). Legacy routes are unchanged; the only edit to an older operation is that the approval workflow `subject_type` enum gained four values.

| Operation | Method and path | Permission | Legacy resources reused | Status |
|---|---|---|---|---|
| actBilling | POST /billing-batches/{id}/actions | billing:action | /invoices, /demand-letters, /milestones/actions, /payment-plans/{plan_id}/stages/{seq}/complete | implemented, integration-tested |
| actException | POST /planning-exceptions/{id}/actions | planning:resolve | /approval-requests | implemented, integration-tested |
| actFollowup | POST /collection-followups/{id}/actions | collections:action | /payment-reminders/rules, /payment-reminders/logs | implemented, integration-tested |
| actLoan | POST /customer-loans/{id}/actions | loans:action | /demand-letters/{letter_id}/disbursal-pack, /payments | implemented, integration-tested |
| actMarketingPlan | POST /marketing-plans/{id}/actions | marketing_planning:action | /marketing/summary, /marketing/spend, /lead-campaigns | implemented, integration-tested |
| actPaymentSubmission | POST /payment-submissions/{id}/actions | payment_evidence:action | /payments, /payments/actions, /bank-statements, /reconciliation/actions | implemented, integration-tested |
| actRefund | POST /refund-requests/{id}/actions | refunds:action | /bookings/{booking_id}/settlement, /payments/actions | implemented, integration-tested |
| actSalesPlan | POST /sales-plans/{plan_id}/actions | sales_planning:action | /sales-targets, /sales-targets/report, /bookings, /units | implemented, integration-tested |
| ageing | GET /receivables/ageing | collections:view | /invoices, /invoices/stats | implemented, integration-tested |
| collections | GET /collection-forecasts | collections:view | /inflow-projections, /sales-targets/report | implemented, integration-tested |
| compareScenarios | POST /forecast-scenarios/compare | forecast:view | /feasibility-scenarios, /budget-versions | implemented, integration-tested |
| confirmImport | POST /planning-imports/confirm | planning:import | /inventory/import | implemented, integration-tested |
| createBillingBatch | POST /billing-batches | finance:invoice | /invoices, /demand-letters, /milestones/actions, /payment-plans/{plan_id}/stages/{seq}/complete | implemented, integration-tested |
| createDisbursement | POST /customer-loans/{id}/disbursements | loans:request | /demand-letters/{letter_id}/disbursal-pack, /payments | implemented, integration-tested |
| createExport | POST /planning-exports | planning:export | /units/export | implemented, integration-tested |
| createFollowup | POST /collection-followups | collections:create | /payment-reminders/rules, /payment-reminders/logs | implemented, integration-tested |
| createLoan | POST /customer-loans | loans:create | /demand-letters/{letter_id}/disbursal-pack, /payments | implemented, integration-tested |
| createMarketingPlan | POST /marketing-plans | marketing_planning:create | /marketing/summary, /marketing/spend, /lead-campaigns | implemented, integration-tested |
| createPaymentRule | POST /payment-milestone-mappings | billing_rules:create | /payment-plans, /schedule-milestones, /milestones, /unit-milestones | implemented, integration-tested |
| createPaymentSubmission | POST /payment-submissions | payment_evidence:create | /payments, /payments/actions, /bank-statements, /reconciliation/actions | implemented, integration-tested |
| createRefund | POST /refund-requests | refunds:create | /bookings/{booking_id}/settlement, /payments/actions | implemented, integration-tested |
| createSalesPlan | POST /sales-plans | sales_planning:create | /sales-targets, /sales-targets/report, /bookings, /units | implemented, integration-tested |
| createScenario | POST /forecast-scenarios | forecast:create | /feasibility-scenarios, /budget-versions | implemented, integration-tested |
| downloadPlanningFile | GET /planning-files/{document_id}/download | planning:download | /documents, /documents/{document_id}/download | implemented, integration-tested |
| financialHealth | GET /financial-health | forecast:view | /cash-flow, /profit-loss, /planning-summary | implemented, integration-tested |
| financialPosition | GET /bookings/{booking_id}/financial-position | finance:view | /bookings/{booking_id}/finance, /invoices, /payments | implemented, integration-tested |
| funding | GET /funding-requirements | forecast:view | /cash-flow, /finance-configurations | implemented, integration-tested |
| getBillingBatch | GET /billing-batches/{id} | finance:view | /invoices, /demand-letters, /milestones/actions, /payment-plans/{plan_id}/stages/{seq}/complete | implemented, integration-tested |
| getEvidence | GET /payment-submissions/{id}/evidence | payment_evidence:view | /payments, /payments/actions, /bank-statements, /reconciliation/actions | implemented, integration-tested |
| getFollowup | GET /collection-followups/{id} | collections:view | /payment-reminders/rules, /payment-reminders/logs | implemented, integration-tested |
| getForecast | GET /cashflow-forecasts/{id} | forecast:view | /cash-flow, /inflow-projections, /expenses, /investments | implemented, integration-tested |
| getForecastJob | GET /forecast-jobs/{job_id} | forecast:view | /cash-flow | implemented, integration-tested |
| getLoan | GET /customer-loans/{id} | loans:view | /demand-letters/{letter_id}/disbursal-pack, /payments | implemented, integration-tested |
| getMarketingPlan | GET /marketing-plans/{id} | marketing_planning:view | /marketing/summary, /marketing/spend, /lead-campaigns | implemented, integration-tested |
| getPaymentPlanVersion | GET /payment-plans/{plan_id}/version | finance:view | /payment-plans | implemented, integration-tested |
| getPaymentRule | GET /payment-milestone-mappings/{id} | billing_rules:view | /payment-plans, /schedule-milestones, /milestones, /unit-milestones | implemented, integration-tested |
| getPaymentSubmission | GET /payment-submissions/{id} | payment_evidence:view | /payments, /payments/actions, /bank-statements, /reconciliation/actions | implemented, integration-tested |
| getPlanningAccess | GET /planning-access | planning:view | /workflow-summary | implemented, integration-tested |
| getPlanningConfiguration | GET /planning-configuration | planning:view | /finance-configurations, /commercial-rules | implemented, integration-tested |
| getRefund | GET /refund-requests/{id} | refunds:view | /bookings/{booking_id}/settlement, /payments/actions | implemented, integration-tested |
| getSalesPlan | GET /sales-plans/{plan_id} | sales_planning:view | /sales-targets, /sales-targets/report, /bookings, /units | implemented, integration-tested |
| getScenario | GET /forecast-scenarios/{id} | forecast:view | /feasibility-scenarios, /budget-versions | implemented, integration-tested |
| getStatement | GET /bookings/{booking_id}/financial-statement | finance:view | /bookings/{booking_id}/finance, /invoices, /payments | implemented, integration-tested |
| listExceptions | GET /planning-exceptions | planning:view | /approval-requests | implemented, integration-tested |
| listFollowups | GET /collection-followups | collections:view | /payment-reminders/rules, /payment-reminders/logs | implemented, integration-tested |
| listForecastEntries | GET /cashflow-forecasts/{id}/entries | forecast:view | /cash-flow, /inflow-projections, /expenses, /investments | implemented, integration-tested |
| listLoans | GET /customer-loans | loans:view | /demand-letters/{letter_id}/disbursal-pack, /payments | implemented, integration-tested |
| listMarketingPlans | GET /marketing-plans | marketing_planning:view | /marketing/summary, /marketing/spend, /lead-campaigns | implemented, integration-tested |
| listPaymentRules | GET /payment-milestone-mappings | billing_rules:view | /payment-plans, /schedule-milestones, /milestones, /unit-milestones | implemented, integration-tested |
| listPaymentSubmissions | GET /payment-submissions | payment_evidence:view | /payments, /payments/actions, /bank-statements, /reconciliation/actions | implemented, integration-tested |
| listPlanningApprovals | GET /planning-approvals | planning:review | /approval-requests, /approval-workflows | implemented, integration-tested |
| listPlanningAudit | GET /planning-audit | planning:audit | /approval-requests/{request_id}/actions | implemented, integration-tested |
| listRefunds | GET /refund-requests | refunds:view | /bookings/{booking_id}/settlement, /payments/actions | implemented, integration-tested |
| listSalesPlans | GET /sales-plans | sales_planning:view | /sales-targets, /sales-targets/report, /bookings, /units | implemented, integration-tested |
| listScenarios | GET /forecast-scenarios | forecast:view | /feasibility-scenarios, /budget-versions | implemented, integration-tested |
| marketingPerformance | GET /marketing-plans/{id}/performance | marketing_planning:view | /marketing/summary, /marketing/spend, /lead-campaigns | implemented, integration-tested |
| previewBilling | POST /billing-batches/preview | finance:invoice | /invoices, /demand-letters, /milestones/actions, /payment-plans/{plan_id}/stages/{seq}/complete | implemented, integration-tested |
| previewImport | POST /planning-imports/preview | planning:import | /inventory/import | implemented, integration-tested |
| previewMarketing | POST /marketing-plans/preview | marketing_planning:view | /marketing/summary, /marketing/spend, /lead-campaigns | implemented, integration-tested |
| previewSalesPlan | POST /sales-plans/preview | sales_planning:view | /sales-targets, /sales-targets/report, /bookings, /units | implemented, integration-tested |
| recalculate | POST /cashflow-forecasts/recalculate | forecast:calculate | /cash-flow, /inflow-projections, /expenses, /investments | implemented, integration-tested |
| salesPerformance | GET /sales-plans/{plan_id}/performance | sales_planning:view | /sales-targets, /sales-targets/report, /bookings, /units | implemented, integration-tested |
| updateMarketingPlan | PATCH /marketing-plans/{id} | marketing_planning:edit | /marketing/summary, /marketing/spend, /lead-campaigns | implemented, integration-tested |
| updatePaymentRule | PATCH /payment-milestone-mappings/{id} | billing_rules:edit | /payment-plans, /schedule-milestones, /milestones, /unit-milestones | implemented, integration-tested |
| updatePlanningConfiguration | PATCH /planning-configuration | planning:configure | /finance-configurations, /commercial-rules | implemented, integration-tested |
| updateSalesPlan | PATCH /sales-plans/{plan_id} | sales_planning:edit | /sales-targets, /sales-targets/report, /bookings, /units | implemented, integration-tested |
| updateScenario | PATCH /forecast-scenarios/{id} | forecast:edit | /feasibility-scenarios, /budget-versions | implemented, integration-tested |
| uploadPlanningFile | POST /planning-files | planning:upload | /documents, /documents/{document_id}/download | implemented, integration-tested |
