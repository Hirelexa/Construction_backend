# Requirement: Marketing and Sales lead management (as provided by the user)

The user's priority table (the core of the Campaign page):

| Module | Purpose | Example |
|---|---|---|
| Lists | Saved collections of selected leads | November property exhibition leads |
| Segments | Automatically categorized leads based on business rules | Hot leads with a budget above ₹1 Cr |
| Campaigns | Marketing activities targeting an audience | Weekend site visit invitation |

The user then asked for (all built since): more lead fields (BHK preference, buying timeline, city/NRI) so segments
like "3 BHK buyers within 90 days" work; smarter segment rules ("any of" between conditions, grouped conditions);
sending campaigns through WhatsApp, email, SMS and AI calling with consent and opt-out tracking on each lead;
automations (e.g. "send a WhatsApp when a new lead arrives", "move to re-engagement after 3 missed calls"); lead
scoring and analytics (cost per lead, source-to-booking conversion, attribution). Duplicates must be handled
everywhere (a lead exists once; lists and campaigns hold each person once).

The full requirement text the user shared follows (verbatim apart from removed chart styling).

---

For the Marketing and Sales CRM module within ConstructOS, I would structure the entire lead management ecosystem
around a centralized Lead Master, connected to lead acquisition sources, lists, segments, campaigns, automation
workflows and the sales pipeline.

The fundamental design principle is that a lead should exist only once in the Lead Master but can belong to multiple
lists, segments and campaigns simultaneously. Each of these serves a different business purpose.

## 1. Relationship between marketing modules

Diagram: LEAD ACQUISITION SOURCES (Google Ads, Meta Ads, Website, Property portals, Walk-ins, Referrals, WhatsApp,
Excel / API, Channel partners) → Lead ingestion & validation (Deduplication · Attribution · Consent · Enrichment) →
CENTRAL LEAD MASTER (single source of truth) → Lists (curated / static audiences) and Segments (rule-based /
dynamic audiences) → Marketing campaigns (WhatsApp · Email · SMS · AI calling) → Engagement & qualification
(Responses · Lead scoring · Follow-ups) → Sales CRM pipeline (Qualified → Site visit → Booking → Customer). A dashed
feedback arrow goes from Engagement & qualification back to the Lead Master.

Campaign responses continuously update the Lead Master, which can automatically change segment membership and lead
qualification. Qualified leads can also enter Sales CRM directly without a nurturing campaign.

## 2. Difference between leads, lists, segments and campaigns

| Module | Purpose | Example |
|---|---|---|
| Lead Sources | Where the lead originated | Google Ads, Facebook, website |
| Leads | Central database of individual prospects | Customer interested in a 3 BHK |
| Lists | Saved collections of selected leads | November property exhibition leads |
| Segments | Automatically categorized leads based on business rules | Hot leads with a budget above ₹1 Cr |
| Campaigns | Marketing activities targeting an audience | Weekend site visit invitation |
| Automation | Determines what action happens next | Send WhatsApp after lead registration |
| Sales CRM | Converts qualified prospects into customers | Site visit, negotiation, booking |
| Analytics | Measures marketing and sales effectiveness | Cost per lead, conversion rate, ROI |

Lists and segments are not separate stages of the lead lifecycle. They are different ways of grouping records from
the same Lead Master. The existing ConstructOS specifications already establish lead-source tracking, campaign
budgets, cost per lead, contact updates shared with CRM, sales assignments, follow-ups and site visits. The lists and
dynamic segmentation layer should extend this architecture rather than create another independent CRM database.

## 3. Lead sources and integrations

| Source category | Lead source | Capture mechanism |
|---|---|---|
| Paid marketing | Google Ads | Lead forms, landing pages, API |
| Paid marketing | Facebook Ads | Meta lead form integration |
| Paid marketing | Instagram Ads | Meta lead form integration |
| Paid marketing | YouTube Ads | Landing pages and tracking |
| Organic marketing | Google Search | Website enquiry forms |
| Organic marketing | Social media | Enquiry forms and messages |
| Property portals | 99acres, Magicbricks, Housing.com | API, email ingestion or import |
| Direct marketing | WhatsApp | WhatsApp Business API |
| Direct marketing | Inbound calls | Telephony integration |
| Offline marketing | Walk-ins | Front-office lead entry |
| Offline marketing | Property exhibitions | QR code, forms, Excel |
| Partner marketing | Channel partners | Partner portal |
| Referral | Existing customers | Referral forms |
| Database | Historical leads | CSV/Excel upload |
| Outbound marketing | AI calling | Calling platform integration |

Integration availability will depend on the respective provider's API access.
Lead Sources screen (illustrative): "Lead Sources — Manage acquisition channels and integrations", + Add Source;
tiles Total sources 12, Active integrations 8, Unique leads 6,000; cards per source (Google Ads · Paid search · 2,400
leads · Connected; Meta Ads · Paid social · 1,800 · Connected; Website · Organic/direct · 650 · Connected; Property
portals · Third-party · 500 · Connected; Channel partners · Partner network · 350 · Active; Offline / Walk-ins ·
Manual capture · 300 · Active). Every source configuration should include project mapping, field mapping,
integration credentials, last synchronization, default lead owner, assignment rules and duplicate-handling rules.

## 4. Lead Master – centralized leads table

Irrespective of where a lead comes from, it should be available in the centralized Leads screen.

| Category | Fields |
|---|---|
| Personal information | Name, mobile, email, city |
| Acquisition | Original source, latest source, source category |
| Attribution | Campaign ID, ad group, ad ID, UTM parameters |
| Project preference | Project, location, tower |
| Property preference | 2 BHK, 3 BHK, 4 BHK, villa |
| Financial preference | Minimum budget, maximum budget, financing requirement |
| Buying intention | Immediate, 30 days, 90 days, 6 months |
| Lead temperature | Hot, warm, cold, unknown |
| Lifecycle | New, nurturing, qualified, opportunity, converted |
| Contact status | Not contacted, contacted, non-responsive |
| Engagement | WhatsApp replies, call outcomes, email interactions |
| Ownership | Sales manager, assigned executive |
| Classification | Tags, lists, segments |
| Compliance | Channel consent, opt-out status |
| Follow-up | Last contacted, next follow-up date |

Leads screen (illustrative): "All Leads — Centralized prospect database", Import, + Add Lead; tiles Total 6,000, Hot
840, Warm 1,760, Cold 2,100; filters All sources, All projects, Budget, Lead status, More filters; table Lead,
Source, Budget, Type (Hot/Warm/Cold); bulk actions: Add to list, Create segment, Assign owner, Add to campaign.
From the Leads table, users should be able to select individual or multiple leads and perform bulk actions without
duplicating records.

## 5. Lists – static grouping of leads

A list is a manually curated or explicitly populated collection of leads. For example, you conduct a property
exhibition and receive 500 leads. You upload them into the Lead Master and associate them with a list called
November Property Expo 2026.

| List category | Example list name |
|---|---|
| Event-based | November Property Expo |
| Database-based | Historical 2025 Database |
| Project-based | Fern Pre-launch Prospects |
| Partner-based | Channel Partner A Leads |
| Sales-based | Sales Manager Shortlisted Leads |
| VIP-based | Premium Investors |
| Import-based | November Excel Import |
| Referral-based | Existing Customer Referrals |

Lists screen (illustrative): "Lists — Manage curated marketing audiences", + Create List; cards with name, category,
member count (November Property Expo · Event-based · 500; Fern Pre-launch · Project-based · 1,250; Historical
Database · Imported · 2,400; Premium Investors · Manually curated · 180; Channel Partner Leads · Partner-based · 350;
Customer Referrals · Referral-based · 120). Sample lists; membership can overlap. A lead can be part of the November
Property Expo list, Premium Investors list and Fern Pre-launch list at the same time. Membership remains unchanged
until a user or an explicitly configured automation adds or removes the lead.

## 6. Segments – intelligent categorization of leads

Unlike lists, segments are dynamically generated using rules and conditions. For example, you want to identify all
prospects who are interested in a 3 BHK, have a budget above ₹1 crore and are planning to purchase within 90 days.
You do not need to manually select those leads. You create a segment.

| Segment category | Example segments |
|---|---|
| Demographic | Hyderabad prospects, NRI investors |
| Source-based | Google Ads leads, Meta leads |
| Project-based | Fern interested prospects |
| Property-based | 3 BHK buyers, villa buyers |
| Budget-based | Below ₹75L, ₹75L–₹1Cr, above ₹1Cr |
| Intent-based | Immediate buyers, long-term investors |
| Engagement-based | WhatsApp responders, brochure downloaded |
| Lifecycle-based | New leads, qualified leads |
| Behavioural | Site visit completed, missed site visit |
| Re-engagement | No response in 7 days, inactive for 30 days |
| Conversion-based | Negotiation pending, booking pending |
| AI-based | High conversion probability, high intent |

Interactive segment builder (illustrative): "Create Dynamic Segment — Match all of the following conditions (AND)":
Project Fern; Property preference 3 BHK; Minimum budget ₹100 lakh; Lead source All; Lead temperature All; Purchase
timeline Within 90 days; "Matching audience 271 leads, 4.5% of database"; Copy segment configuration. In the actual
application, the segment should automatically update whenever a lead's profile, budget, engagement or lifecycle
changes. The segment builder should also support AND/OR conditions, exclusions, nested condition groups and
relative date filters.

## 7. Campaigns – acquisition and engagement

Two types of campaigns within the Marketing module:
- Acquisition campaigns (generate new leads): Google Ads, Facebook Ads, Instagram Ads, Property exhibitions, Project
  launch advertisements.
- Engagement campaigns (nurture existing leads): WhatsApp campaigns, Email campaigns, AI calling campaigns, SMS
  campaigns, Site visit invitations.
Acquisition campaigns exist before a lead is generated, whereas engagement campaigns generally target leads already
present in the database.

Campaign relationships diagram: Acquisition campaign (Google / Meta Ads) → Lead source (Integration / Form) → Lead
Master (unique lead records) → Lists (static membership) and Segments (dynamic rules) → Engagement campaign
(WhatsApp / AI / Email).

Campaign creation workflow:
1. Campaign details: campaign name, type, objective, project, owner, budget and schedule.
2. Audience selection: select one or multiple lists, segments or individually selected leads for engagement
   campaigns. For acquisition campaigns, configure the external advertising audience.
3. Exclusion rules: exclude opted-out leads, already booked customers, duplicate recipients and recently contacted
   prospects where appropriate.
4. Channel selection: WhatsApp, email, SMS, AI calling or a multichannel sequence.
5. Content and templates: brochures, project images, floor plans, videos, approved message templates and AI calling
   scripts.
6. Schedule and automation: immediate execution, scheduled execution, recurring campaigns or event-triggered
   journeys.
7. Review and approval: audience count, estimated cost, content approval, consent validation and campaign launch.
8. Campaign performance: delivery, engagement, responses, qualified leads, site visits, bookings and revenue
   attribution.

## 8. End-to-end practical example – Fern project

6,000 unique leads (Google Ads 2,400 (40%), Meta Ads 1,800 (30%), Website 650, Property portals 500, Channel partners
350, Walk-ins 300).
Step 1 Lead capture: all leads enter the Lead Master; a repeat enquiry from another source is recognised as the
existing lead and recorded as an additional acquisition touchpoint.
Step 2 Categorization by temperature: Hot 840 → immediate sales follow-up; Warm 1,760 → AI qualification and
nurturing; Cold 2,100 → long-term nurturing; Unknown 1,300 → AI calling or qualification form.
Step 3 Create lists: project launch, property exhibitions, historical databases, selected premium customers.
Step 4 Create dynamic segments (counts can overlap): High-budget buyers 950, 3 BHK interested 2,200, Immediate buyers
480, Non-responsive leads 1,450, Site visit pending 320, NRI investors 250.
Step 5 Launch targeted campaigns: Fern project introduction → New leads → WhatsApp; Premium 3 BHK launch →
High-budget 3 BHK buyers → WhatsApp + Email; Weekend site visit → Qualified leads without visits → WhatsApp + AI
calling; Lead qualification → Unknown-intent leads → AI calling; Missed site visit → No-show prospects → WhatsApp;
Re-engagement → Non-responsive leads → AI calling; NRI investor outreach → NRI investors → Email + scheduled calls;
Booking assistance → Negotiation-stage prospects → Sales-assisted follow-up.
Step 6 Capture responses and update leads: e.g. a WhatsApp reply "I am interested in a 3 BHK. My budget is ₹1.4
crore, and I can visit the site this weekend." — the AI agent can extract the information and update the lead
profile, subject to validation rules (property preference 3 BHK, budget ₹1.4 Cr, purchase intent High, status New →
Marketing qualified, next action Confirm site visit; automatically matched segments: 3 BHK Buyers, Above ₹1 Cr, High
Intent, Site Visit Pending). The lead is then routed to the appropriate sales executive. Once the site visit is
confirmed, the lead automatically exits the Site Visit Pending segment and enters the Site Visit Scheduled segment.

## 9. Lead lifecycle versus lead temperature

These should be maintained as separate fields. Lifecycle (where the customer is in the buying journey): 1 New lead,
2 Contact initiated, 3 Contact established, 4 Marketing qualified (MQL), 5 Sales accepted (SAL), 6 Sales qualified
(SQL), 7 Opportunity created, 8 Site visit scheduled, 9 Site visit completed, 10 Negotiation, 11 Booking confirmed,
12 Converted to customer. Temperature: Hot, Warm, Cold, Unknown — indicates buying intent independently of lifecycle
stage. You should also maintain non-responsive, disqualified, lost and on-hold outcomes, with reason codes and
reactivation rules. A hot lead can still be at the New Lead stage; a customer who has completed a site visit can
become cold if their purchase plans change.

## 10. Marketing automation workflows

| Trigger | Condition | Automated action |
|---|---|---|
| New lead captured | Valid mobile and WhatsApp consent | Send welcome message |
| New lead captured | Existing matching identity | Update existing lead and source history |
| Lead added to database | Project identified | Assign relevant project team |
| Customer responds | Budget and buying intent identified | Update profile and segment membership |
| No response | After 24 hours | Initiate permitted follow-up |
| No response | After 3 attempts | Move to re-engagement audience |
| High lead score | Qualification criteria satisfied | Route to Sales CRM |
| Site visit scheduled | Confirmation received | Send visit confirmation |
| Site visit approaching | 24 hours before visit | Send reminder |
| Site visit missed | No-show recorded | Trigger rescheduling workflow |
| Booking confirmed | Booking validated | Stop acquisition and nurturing sequences |
| Customer opts out | Any outbound channel | Suppress marketing on that channel |

AI agents can assist with qualification, scoring, language detection, follow-up recommendations and call summaries.
Sales executives should retain control over material commitments, pricing and booking decisions.

## 11. Recommended marketing module sidebar

OVERVIEW: Dashboard. ACQUISITION: Lead Sources, Ad Campaigns, Forms & Landing Pages, Lead Imports. AUDIENCE: All
Leads, Lists, Segments, Tags, Lead Scoring. ENGAGEMENT: Campaigns, WhatsApp, AI Calling, Email & SMS, Automations,
Templates. MARKETING OPERATIONS: Campaign Calendar, Budgets, Creative Assets, Agencies, Approvals. PERFORMANCE:
Analytics, Attribution. Settings.
Marketing Dashboard (illustrative): Acquisition to conversion — Total leads 6,000, Qualified 1,800, Site visits 540,
Bookings 108; funnel 6,000 → 4,200 contacted → 1,800 qualified → 540 site visits → 108 bookings; lead-to-booking
1.8%. The existing campaign calendar, creative approvals, budget management and agency workflows should remain part
of Marketing Operations, consistent with the earlier ConstructOS screen designs.

## 12. Database relationships – for the development team

leads (central identity and profile), lead_sources, source_integrations, lead_touchpoints (acquisition and
attribution history), lead_interests (multiple project and property interests), lead_tags, lists, list_members,
segments, segment_rules, campaigns, campaign_audiences (selected lists, segments and exclusions), campaign_members
(actual recipients), campaign_events (delivery, replies, clicks and outcomes), lead_activities, lead_scores,
lead_consents (channel-specific permissions), automation_workflows, automation_executions, opportunities,
site_visits, bookings, customers. Dynamic segments should be evaluated against the Lead Master. Campaign recipients
should be recorded separately at execution time so that historical campaign reports remain accurate even when
segment membership changes later. All relationships must enforce company-level tenant isolation and project-level
access permissions.

## 13. Marketing analytics and KPIs

| KPI | Calculation |
|---|---|
| Cost per lead (CPL) | Marketing spend ÷ acquired leads |
| Cost per qualified lead | Spend ÷ qualified leads |
| Lead qualification rate | Qualified leads ÷ total leads |
| Contact rate | Contacted leads ÷ total leads |
| Campaign response rate | Responding recipients ÷ reached recipients |
| Site visit conversion | Completed visits ÷ qualified leads |
| Site visit no-show rate | Missed visits ÷ scheduled visits |
| Booking conversion | Booked leads ÷ total leads |
| Customer acquisition cost | Acquisition costs ÷ new customers |
| Return on ad spend | Attributed revenue ÷ ad spend |
| Lead response time | Time between capture and first response |

Source-to-booking performance (illustrative lead-to-booking rates): Channel partners 4%, Walk-ins 3%, Website 2%,
Google Ads 1.75%, Property portals 1.6%, Meta Ads 1.22%. The analytics module should support first-touch, last-touch
and multi-touch attribution, without counting the same booking multiple times in consolidated totals.

## 14. Ownership between Marketing, Sales and Post-Sales

Marketing: lead source configuration, lead acquisition (with Sales), lists and segments, campaign management, AI lead
qualification (with Sales), lead assignment (with Sales). Sales: sales follow-up, site visit management, negotiation
and pricing, booking confirmation, customer onboarding (with Post-Sales). Post-Sales: payment schedules, agreements
and registration, property handover.

## 15. Final recommended architecture

Acquisition (Ads · Integrations · Forms · Offline sources) → Lead Management (Lead Master · Deduplication ·
Attribution) → Audience Management (Lists · Segments · Tags · Scoring) → Campaign Management (WhatsApp · Email · SMS ·
AI calling) → Marketing Automation (Triggers · Conditions · Actions · Qualification) → Sales CRM (Opportunities · Site
visits · Negotiation · Booking) → Post-Sales CRM (Customers · Payments · Registration · Handover). Shared platform
services: AI agents · Analytics · RBAC · Audit · Consent · Integrations.

Key decisions: Leads represent who the prospective customers are. Sources represent where they came from. Lists
represent explicitly selected collections of leads. Segments represent leads satisfying business conditions.
Campaigns represent acquisition or engagement activities. Automations determine when and how actions are performed.
Opportunities represent potential sales against specific projects. Bookings represent successful sales transactions.
Customers represent the ongoing post-sales relationship.

(The author noted: the dynamic segmentation engine, campaign audience relationships, proposed sidebar, database
extensions and illustrative screens are recommended additions, not confirmation that these features already exist.)
