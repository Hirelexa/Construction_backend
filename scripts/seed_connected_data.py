"""Seed connected marketing flow data for demo / Cedar project.

Creates interconnected Spends, Message Templates, Segments, Lists, Campaigns,
and Automations so the end-to-end campaign tracking and AI calling flow is visible.
"""

import asyncio
import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

PROJECT_ID = uuid.UUID("a1f54ae3-5040-4e14-be83-2c967421098b")
ORG_ID = uuid.UUID("669f413c-4955-46aa-9014-1584db1a819b")
USER_ID = uuid.UUID("63182031-2a9d-41c2-9e4c-833d32744c11")  # Sai


async def seed() -> None:
    engine = create_async_engine("postgresql+asyncpg://postgres:12345@localhost:5432/construction")
    async with engine.begin() as conn:
        print("Connected to database. Starting seeding...")

        # 1. Fetch source map
        sources_res = await conn.execute(text("SELECT id, name FROM lead_sources"))
        sources = {row[1]: row[0] for row in sources_res.fetchall()}

        # 2. Add Spend Entries for channels matching campaigns
        spend_data = [
            (
                "Google Ads",
                Decimal("65000.00"),
                "Q4 High-Intent Search",
                "Google Adwords Campaign - Keywords & PPC",
            ),
            (
                "Hoardings",
                Decimal("45000.00"),
                "Jubilee Hills Billboard Wave",
                "Jubilee Hills Checkpost Billboard B1",
            ),
            (
                "Newspaper",
                Decimal("30000.00"),
                "Times Property Print Feature",
                "Times of India Half Page Color Ad",
            ),
            (
                "Instagram",
                Decimal("25000.00"),
                "Social Retargeting Drive",
                "Instagram Sponsored Video Stories",
            ),
            (
                "Facebook",
                Decimal("15000.00"),
                "Social Retargeting Drive",
                "Facebook Carousel Adverts - 3BHK Luxury",
            ),
            (
                "AI calling",
                Decimal("15000.00"),
                "Sarvam Automated Outbound Call Blitz",
                "Sarvam AI Telephony Gateway Credits",
            ),
            (
                "Events & exhibitions",
                Decimal("80000.00"),
                "HITEX Property Expo 2026",
                "Exhibition Stall B4 at HITEX Hyderabad",
            ),
            (
                "WhatsApp",
                Decimal("12000.00"),
                "WhatsApp Direct Nurture",
                "Meta WhatsApp Business API Messages",
            ),
        ]

        today_val = datetime.now(UTC).date()

        for s_name, amt, camp_name, note in spend_data:
            s_id = sources.get(s_name)
            if s_id:
                exists = await conn.scalar(
                    text(
                        "SELECT id FROM spend_entries WHERE project_id = :p AND source_id = :s AND campaign = :c"
                    ),
                    {"p": PROJECT_ID, "s": s_id, "c": camp_name},
                )
                if not exists:
                    await conn.execute(
                        text("""
                        INSERT INTO spend_entries
                        (id, organization_id, project_id, source_id, spend_date, amount, origin, note, campaign, created_by, created_by_label, version, created_at, updated_at)
                        VALUES
                        (:id, :org, :p, :s, :spend_date, :amt, 'manual', :note, :c, :u, 'Sai', 1, now(), now())
                    """),
                        {
                            "id": uuid.uuid4(),
                            "org": ORG_ID,
                            "p": PROJECT_ID,
                            "s": s_id,
                            "spend_date": today_val,
                            "amt": amt,
                            "note": note,
                            "c": camp_name,
                            "u": USER_ID,
                        },
                    )
                    print(f"Added spend for {s_name}: ₹{amt} ({camp_name})")

        # 3. Create Message Templates (WhatsApp, Email, SMS)
        tpl_data = [
            (
                "WhatsApp Project Brochure & Pricing",
                "whatsapp",
                None,
                "Hello {{name}}, thank you for your interest in Cedar Hyderabad! 🌿 Here is your digital brochure and detailed floor plan: {{asset_1}}. Our project advisor is available at your convenience.",
                "approved",
                "cedar_brochure_v1",
            ),
            (
                "Post-AI Call Summary & Special Offer",
                "whatsapp",
                None,
                "Hi {{name}}, as discussed on our AI consultation, Cedar features luxury 2 & 3 BHK residences starting from ₹1.2 Cr in prime Financial District. View full price breakup: {{asset_1}}.",
                "approved",
                "cedar_ai_followup_v1",
            ),
            (
                "Site Visit Confirmation SMS",
                "sms",
                None,
                "Cedar Hyderabad: Your site visit has been scheduled. Location: Financial District, Nanakramguda. Map: https://maps.example.com/cedar. Contact: +91 7965850444.",
                "approved",
                None,
            ),
            (
                "Executive Welcome Email - Cedar Hyderabad",
                "email",
                "Welcome to Cedar Hyderabad - Luxury Apartments in Financial District",
                "Dear {{name}},\n\nThank you for exploring Cedar Hyderabad. Set amidst lush greenery in the Financial District, Cedar offers premium 2, 3 & 4 BHK residences with world-class clubhouse amenities.\n\nAttached is our project master plan and price schedule.\n\nWarm regards,\nSales Team, Cedar Hyderabad",
                "approved",
                None,
            ),
        ]

        templates = {}
        for name, channel, subject, body, approval, prov_id in tpl_data:
            t_row = (
                await conn.execute(
                    text("SELECT id FROM message_templates WHERE project_id = :p AND name = :name"),
                    {"p": PROJECT_ID, "name": name},
                )
            ).fetchone()
            if t_row:
                templates[name] = t_row[0]
            else:
                tid = uuid.uuid4()
                await conn.execute(
                    text("""
                    INSERT INTO message_templates
                    (id, organization_id, project_id, name, channel, subject, body, provider_template_id, approval, approval_note, created_by, approved_by, approved_at, version, created_at, updated_at)
                    VALUES
                    (:id, :org, :p, :name, :channel, :subject, :body, :prov_id, :approval, 'Approved for production use', :u, :u, now(), 1, now(), now())
                """),
                    {
                        "id": tid,
                        "org": ORG_ID,
                        "p": PROJECT_ID,
                        "name": name,
                        "channel": channel,
                        "subject": subject,
                        "body": body,
                        "prov_id": prov_id,
                        "approval": approval,
                        "u": USER_ID,
                    },
                )
                templates[name] = tid
                print(f"Created template: {name} ({channel})")

        # 4. Create Rule-based Segments
        g_ads_id = str(sources["Google Ads"])
        hoard_id = str(sources["Hoardings"])
        news_id = str(sources["Newspaper"])
        ai_id = str(sources["AI calling"])

        seg_data = [
            (
                "Google Ads - Booked Opportunities",
                "Booked leads originating from Google Ads PPC campaigns",
                {"source_id": [g_ads_id], "rating": ["Booked"]},
            ),
            (
                "Physical Marketing Responders",
                "Interested prospects from Newspaper and Hoardings",
                {"source_id": [hoard_id, news_id]},
            ),
            (
                "AI Calling Hot Leads",
                "High interest leads engaged via Sarvam AI voice calls",
                {"source_id": [ai_id], "rating": ["Hot", "Warm"]},
            ),
            (
                "High Intent Digital Pipeline",
                "Active and converted prospects from digital channels",
                {
                    "source_id": [
                        g_ads_id,
                        str(sources["Instagram"]),
                        str(sources["Facebook"]),
                    ],
                    "rating": ["Hot", "Warm", "Booked"],
                },
            ),
        ]

        segments = {}
        for sname, sdesc, srules in seg_data:
            s_row = (
                await conn.execute(
                    text("SELECT id FROM lead_segments WHERE project_id = :p AND name = :name"),
                    {"p": PROJECT_ID, "name": sname},
                )
            ).fetchone()
            if s_row:
                segments[sname] = s_row[0]
            else:
                sid = uuid.uuid4()
                await conn.execute(
                    text("""
                    INSERT INTO lead_segments
                    (id, organization_id, project_id, name, description, rules, created_by, created_at, updated_at)
                    VALUES
                    (:id, :org, :p, :name, :desc, CAST(:rules AS jsonb), :u, now(), now())
                """),
                    {
                        "id": sid,
                        "org": ORG_ID,
                        "p": PROJECT_ID,
                        "name": sname,
                        "desc": sdesc,
                        "rules": json.dumps(srules),
                        "u": USER_ID,
                    },
                )
                segments[sname] = sid
                print(f"Created segment: {sname}")

        # 5. Create Static Lists & Populate Members
        list_data = [
            (
                "November Inbound Prospects",
                "sales",
                "Direct inbound leads captured in November",
                [g_ads_id, hoard_id, news_id],
            ),
            (
                "Physical Marketing Campaign List",
                "event",
                "Leads from Hoardings and Times Property newspaper ad",
                [hoard_id, news_id],
            ),
            (
                "Sarvam AI Priority Dial List",
                "database",
                "High priority leads queued for automated voice qualification",
                [ai_id, g_ads_id],
            ),
        ]

        lists = {}
        for lname, lcat, ldesc, match_sources in list_data:
            l_row = (
                await conn.execute(
                    text("SELECT id FROM lead_lists WHERE project_id = :p AND name = :name"),
                    {"p": PROJECT_ID, "name": lname},
                )
            ).fetchone()
            if l_row:
                lid = l_row[0]
            else:
                lid = uuid.uuid4()
                await conn.execute(
                    text("""
                    INSERT INTO lead_lists
                    (id, organization_id, project_id, name, category, description, created_by, version, created_at, updated_at)
                    VALUES
                    (:id, :org, :p, :name, :cat, :desc, :u, 1, now(), now())
                """),
                    {
                        "id": lid,
                        "org": ORG_ID,
                        "p": PROJECT_ID,
                        "name": lname,
                        "cat": lcat,
                        "desc": ldesc,
                        "u": USER_ID,
                    },
                )
                print(f"Created list: {lname}")

                leads_to_add = (
                    await conn.execute(
                        text("""
                    SELECT id FROM leads WHERE project_id = :p AND source_id::text = ANY(:s_list) LIMIT 8
                """),
                        {"p": PROJECT_ID, "s_list": match_sources},
                    )
                ).fetchall()

                for item in leads_to_add:
                    await conn.execute(
                        text("""
                        INSERT INTO lead_list_members (organization_id, project_id, list_id, lead_id, added_by, added_at)
                        VALUES (:org, :p, :lid, :lead_id, :u, now())
                        ON CONFLICT DO NOTHING
                    """),
                        {
                            "org": ORG_ID,
                            "p": PROJECT_ID,
                            "lid": lid,
                            "lead_id": item[0],
                            "u": USER_ID,
                        },
                    )
                print(f"Added {len(leads_to_add)} leads to list '{lname}'")
            lists[lname] = lid

        # 6. Create Campaigns (Connecting Tracking Keys to Marketing Spends!)
        camp_data = [
            (
                "Q4 High-Intent Search & Conversion",
                "acquisition",
                "running",
                "Capture ready buyers searching for luxury flats in Hyderabad Financial District",
                ["whatsapp", "sms", "ai_calling"],
                Decimal("150000.00"),
                Decimal("65000.00"),
                "Q4 High-Intent Search",
                list(segments.values())[:1],
                list(lists.values())[:1],
            ),
            (
                "Jubilee Hills & Financial District Hoardings",
                "acquisition",
                "running",
                "High-impact outdoor branding for Cedar Luxury Residences",
                ["whatsapp", "sms"],
                Decimal("100000.00"),
                Decimal("45000.00"),
                "Jubilee Hills Billboard Wave",
                list(segments.values())[1:2],
                list(lists.values())[1:2],
            ),
            (
                "Times Property Print Feature",
                "acquisition",
                "running",
                "Weekend full-color print spread targeting high-net-worth investors",
                ["whatsapp", "sms", "email"],
                Decimal("80000.00"),
                Decimal("30000.00"),
                "Times Property Print Feature",
                list(segments.values())[1:2],
                list(lists.values())[1:2],
            ),
            (
                "Sarvam AI Telecalling Qualification Drive",
                "engagement",
                "running",
                "Rapid AI voice qualification of fresh inbound leads within 10 minutes",
                ["ai_calling", "whatsapp"],
                Decimal("50000.00"),
                Decimal("15000.00"),
                "Sarvam Automated Outbound Call Blitz",
                list(segments.values())[2:3],
                list(lists.values())[2:3],
            ),
        ]

        for (
            cname,
            ckind,
            cstat,
            cobj,
            cchannels,
            cbudget,
            cactual,
            ctrack,
            c_segs,
            c_lists,
        ) in camp_data:
            c_row = (
                await conn.execute(
                    text("SELECT id FROM lead_campaigns WHERE project_id = :p AND name = :name"),
                    {"p": PROJECT_ID, "name": cname},
                )
            ).fetchone()
            if not c_row:
                cid = uuid.uuid4()
                await conn.execute(
                    text("""
                    INSERT INTO lead_campaigns
                    (id, organization_id, project_id, name, kind, status, objective, channels, owner_id, budget, actual_spend, start_date, end_date, tracking_name, created_by, version, created_at, updated_at)
                    VALUES
                    (:id, :org, :p, :name, :kind, :stat, :obj, :channels, :u, :budget, :actual, :sdate, :edate, :track, :u, 1, now(), now())
                """),
                    {
                        "id": cid,
                        "org": ORG_ID,
                        "p": PROJECT_ID,
                        "name": cname,
                        "kind": ckind,
                        "stat": cstat,
                        "obj": cobj,
                        "channels": cchannels,
                        "u": USER_ID,
                        "budget": cbudget,
                        "actual": cactual,
                        "sdate": date(2026, 11, 1),
                        "edate": date(2026, 12, 31),
                        "track": ctrack,
                    },
                )
                for seg_item in c_segs:
                    await conn.execute(
                        text("""
                        INSERT INTO lead_campaign_audiences (id, organization_id, project_id, campaign_id, segment_id, list_id, include)
                        VALUES (gen_random_uuid(), :org, :p, :cid, :sid, NULL, true)
                    """),
                        {"org": ORG_ID, "p": PROJECT_ID, "cid": cid, "sid": seg_item},
                    )
                for list_item in c_lists:
                    await conn.execute(
                        text("""
                        INSERT INTO lead_campaign_audiences (id, organization_id, project_id, campaign_id, segment_id, list_id, include)
                        VALUES (gen_random_uuid(), :org, :p, :cid, NULL, :lid, true)
                    """),
                        {"org": ORG_ID, "p": PROJECT_ID, "cid": cid, "lid": list_item},
                    )
                print(f"Created campaign: {cname} (Tracking: {ctrack})")

        # 7. Create Automations (Instant AI calling & WhatsApp Nurture)
        auto_data = [
            (
                "Instant AI Voice Call for Fresh Inbound Leads",
                "Initiates an automated Sarvam AI qualification call immediately when a lead is captured",
                "lead_created",
                {},
                None,
                [
                    {"type": "ai_call"},
                    {
                        "type": "create_follow_up",
                        "title": "Check AI call transcript & notes",
                        "due_in_hours": 2,
                    },
                ],
                True,
            ),
            (
                "Sync AI Call Answers to Lead CRM Profile",
                "Extracts budget, BHK preference and possession timeline from the AI call and saves to lead",
                "ai_call_completed",
                {"outcomes": ["connected"], "dispositions": ["hot_lead"]},
                None,
                [
                    {"type": "apply_call_answers", "overwrite": False},
                    {"type": "set_rating", "rating": "Hot"},
                ],
                True,
            ),
            (
                "Instant WhatsApp Brochure on Physical Inbound",
                "Sends digital project brochure to leads scanning hoardings or reading newspaper ads",
                "lead_created",
                {},
                {"source_id": [hoard_id, news_id]},
                [
                    {
                        "type": "send_message",
                        "channel": "whatsapp",
                        "template_id": str(templates["WhatsApp Project Brochure & Pricing"]),
                    }
                ],
                True,
            ),
            (
                "Assign Booked Leads to Sales Manager",
                "Automatically assigns high-value booked opportunities to Senior Sales Leadership",
                "booking_confirmed",
                {},
                None,
                [
                    {"type": "assign_owner", "user_id": str(USER_ID)},
                    {"type": "add_label", "label": "VIP-Booked"},
                ],
                True,
            ),
        ]

        for aname, adesc, atrig, aconfig, aconditions, aactions, aactive in auto_data:
            a_row = (
                await conn.execute(
                    text("SELECT id FROM automations WHERE project_id = :p AND name = :name"),
                    {"p": PROJECT_ID, "name": aname},
                )
            ).fetchone()
            if not a_row:
                aid = uuid.uuid4()
                await conn.execute(
                    text("""
                    INSERT INTO automations
                    (id, organization_id, project_id, name, description, active, activated_at, trigger_type, trigger_config, conditions, actions, round_robin_next, created_by, version, created_at, updated_at)
                    VALUES
                    (:id, :org, :p, :name, :desc, :active, now(), :trig, CAST(:tcfg AS jsonb), CAST(:cond AS jsonb), CAST(:acts AS jsonb), 0, :u, 1, now(), now())
                """),
                    {
                        "id": aid,
                        "org": ORG_ID,
                        "p": PROJECT_ID,
                        "name": aname,
                        "desc": adesc,
                        "active": aactive,
                        "trig": atrig,
                        "tcfg": json.dumps(aconfig),
                        "cond": json.dumps(aconditions) if aconditions else None,
                        "acts": json.dumps(aactions),
                        "u": USER_ID,
                    },
                )
                print(f"Created automation: {aname}")

        # 8. Create Public QR & Capture Forms for key sources
        form_data = [
            (
                "Hoardings",
                "Jubilee Hills Billboard QR",
                "Jubilee Hills Billboard Wave",
                "Cedar Luxury Residences — Financial District",
                "Scan to receive the Cedar floor plans, pricing & an instant advisor callback.",
                "frm_cedar_hoarding_jh",
            ),
            (
                "Newspaper",
                "Times Property Print Ad QR",
                "Times Property Print Feature",
                "Explore Cedar Hyderabad — 2, 3 & 4 BHK Homes",
                "Submit your details for the digital brochure and weekend site-visit pass.",
                "frm_cedar_print_times",
            ),
            (
                "Events & exhibitions",
                "HITEX Expo Kiosk QR",
                "HITEX Property Expo 2026",
                "Welcome to the Cedar Stall B4!",
                "Check in to receive exclusive expo pricing & brochure on WhatsApp.",
                "frm_cedar_expo_hitex",
            ),
            (
                "Google Ads",
                "Google Search Landing Form",
                "Q4 High-Intent Search",
                "Book Your Site Visit at Cedar Hyderabad",
                "Get instant floor plans & availability from our sales advisor.",
                "frm_cedar_gads_search",
            ),
        ]

        for s_name, fname, fcamp, fhead, fsub, ftok in form_data:
            s_id = sources.get(s_name)
            if not s_id:
                continue
            f_row = (
                await conn.execute(
                    text("SELECT id FROM lead_capture_forms WHERE token = :tok"),
                    {"tok": ftok},
                )
            ).fetchone()
            if not f_row:
                await conn.execute(
                    text("""
                    INSERT INTO lead_capture_forms
                    (id, organization_id, project_id, source_id, name, token, campaign, headline, subtitle, is_active, submissions_count, created_by, created_at, updated_at)
                    VALUES
                    (:id, :org, :p, :s, :name, :tok, :camp, :head, :sub, true, 0, :u, now(), now())
                """),
                    {
                        "id": uuid.uuid4(),
                        "org": ORG_ID,
                        "p": PROJECT_ID,
                        "s": s_id,
                        "name": fname,
                        "tok": ftok,
                        "camp": fcamp,
                        "head": fhead,
                        "sub": fsub,
                        "u": USER_ID,
                    },
                )
                print(f"Created capture form/QR for {s_name}: {fname} ({ftok})")

    await engine.dispose()
    print("ALL CONNECTED DATA SUCCESSFULLY POPULATED!")


if __name__ == "__main__":
    asyncio.run(seed())
