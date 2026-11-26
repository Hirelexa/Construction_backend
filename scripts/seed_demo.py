"""Load demo data into a LOCAL project, through the running API, so the same rules apply as for a person.

    uv run python scripts/seed_demo.py                      # project "my home" on http://localhost:8000
    uv run python scripts/seed_demo.py --api http://localhost:8001 --project "Cedar"

Needs a running backend and a user that can do everything (``python -m app.cli seed-dev`` creates one).
It fills one project with 48 leads (repeat enquiries included), spend, lists, segments, scoring, campaigns,
templates, consents, a WhatsApp send and automations. WhatsApp and SMS go to the local log provider and email
to the console: nothing reaches a real person. It refuses any server that is not on this machine, and does
nothing when the project already has the demo data.
"""

import argparse
import random
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
MARKER_LIST = "November Property Expo"
TODAY = datetime.now(UTC).date()


class Api:
    """A small client that signs in once and waits out a reloading dev server."""

    def __init__(self, base: str, email: str, password: str) -> None:
        self.client = httpx.Client(base_url=base.rstrip("/") + "/api/v1", timeout=120)
        self.client.headers["Authorization"] = (
            "Bearer "
            + self.call("POST", "/auth/login", {"email": email, "password": password})[
                "access_token"
            ]
        )

    def call(
        self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
    ) -> Any:
        for _ in range(20):
            try:
                response = self.client.request(method, path, json=body, headers=headers)
            except httpx.TransportError:
                time.sleep(2)  # the dev server is reloading
                continue
            if response.status_code >= 500:
                time.sleep(2)
                continue
            if response.status_code >= 400:
                sys.exit(f"{method} {path} -> {response.status_code} {response.text[:400]}")
            return response.json() if response.content else None
        sys.exit(f"{method} {path}: the server does not answer")


def say(text: str) -> None:
    sys.stdout.write(text + "\n")


FIRST = ["Rahul", "Priya", "Arjun", "Neha", "Kiran", "Asha", "Vikram", "Sneha", "Rohit", "Anjali",
         "Suresh", "Kavya", "Arvind", "Divya", "Manoj", "Pooja", "Sanjay", "Meera", "Ravi", "Lakshmi",
         "Naveen", "Swathi", "Harish", "Bhavana", "Venkat", "Shruti", "Ajay", "Keerthi", "Srinivas",
         "Nikhil", "Revathi", "Prakash", "Aparna", "Gopal", "Sindhu", "Mahesh", "Ramya", "Karthik",
         "Deepa", "Anil", "Sunita", "Vamsi", "Hema", "Raghav", "Tejaswi", "Pavan", "Madhuri", "Sai"]  # fmt: skip
LAST = ["Sharma", "Reddy", "Rao", "Gupta", "Kumar", "Iyer", "Naidu", "Varma", "Patel", "Menon",
        "Chowdary", "Pillai", "Joshi", "Nair", "Agarwal", "Goud", "Shetty", "Bhat"]  # fmt: skip
# source names (first one that exists), the campaign leads arrive with, how many
CHANNELS = [
    (("Google Ads",), "Google Search - 3BHK", 12),
    (("Facebook", "Instagram"), "Meta Lead Form - Launch", 9),
    (("Events & exhibitions",), "Diwali Expo 2026", 10),
    (("Walk-in & referral",), None, 7),
    (("WhatsApp",), None, 4),
    (("YouTube ads",), None, 3),
    (("Newspaper", "Hoardings"), None, 3),
]
RATINGS = ["Hot", "Hot", "Warm", "Warm", "Warm", "Cold", "Cold", None]
BUDGETS = [None, 4_500_000, 6_500_000, 8_000_000, 9_500_000, 11_000_000, 12_500_000, 14_000_000,
           16_000_000, 18_000_000, 22_000_000, 25_000_000, 30_000_000]  # fmt: skip
LABELS = [
    [],
    [],
    ["Contacted"],
    ["Prospect/Qualified"],
    ["Site Visit Scheduled"],
    ["Hot"],
    ["Warm"],
]
TYPES = [["2 BHK"], ["3 BHK"], ["3 BHK"], ["2 BHK", "3 BHK"], ["3 BHK", "4 BHK"], ["4 BHK"], ["Villa"],
         ["Plot"], []]  # fmt: skip
TIMELINES = ["immediate", "30_days", "90_days", "90_days", "6_months", "later", None]
CITIES = ["Hyderabad"] * 6 + [
    "Secunderabad",
    "Bengaluru",
    "Chennai",
    "Pune",
    "Vijayawada",
    "Visakhapatnam",
]
ABROAD = ["Dubai", "Singapore", "London", "San Jose", "Sydney", "Toronto"]


def seed(api: Api, project_name: str, rnd: random.Random) -> None:
    me = api.call("GET", "/auth/me")
    me_id = me["id"] if "id" in me else me["user"]["id"]
    projects = api.call("GET", "/projects?limit=100")["items"]
    project = next((p for p in projects if p["name"] == project_name), None)
    if project is None:
        code = "".join(ch for ch in project_name.lower() if ch.isalnum())[:20] or "demo"
        project = api.call("POST", "/projects", {"code": code, "name": project_name})
        say(f"project created: {project_name}")
    p = f"/projects/{project['id']}"
    if any(x["name"] == MARKER_LIST for x in api.call("GET", f"{p}/lead-lists?limit=100")["items"]):
        sys.exit(
            f'"{project_name}" already has the demo data (its {MARKER_LIST} list exists). Nothing done.'
        )
    sources = {
        s["name"]: s["id"] for s in api.call("GET", "/lead-sources")["items"] if s["is_active"]
    }

    def src(*names: str) -> str:
        return str(next((sources[n] for n in names if n in sources), next(iter(sources.values()))))

    # --- leads, with repeat enquiries ---------------------------------------------------------
    leads: list[dict[str, Any]] = []
    nri_numbers = set(rnd.sample(range(48), 7))
    for names, arrived_with, count in CHANNELS:
        for _ in range(count):
            n = len(leads)
            first, last = FIRST[n % len(FIRST)], rnd.choice(LAST)
            body: dict[str, Any] = {
                "source_id": src(*names),
                "first_name": first,
                "last_name": last,
                "phone": f"+91900001{n:04d}",
                "email": f"{first.lower()}.{last.lower()}{n}@example.com",
                "labels": rnd.choice(LABELS),
                "qualification_status": "Qualified"
                if rnd.random() < 0.25
                else "Qualification Pending",
                "property_types": rnd.choice(TYPES),
                "city": rnd.choice(ABROAD) if n in nri_numbers else rnd.choice(CITIES),
                "nri": n in nri_numbers,
            }
            for key, value in (("rating", rnd.choice(RATINGS)), ("budget", rnd.choice(BUDGETS)),
                               ("purchase_timeline", rnd.choice(TIMELINES)), ("campaign", arrived_with)):  # fmt: skip
                if value:
                    body[key] = value
            made = api.call("POST", f"{p}/leads", body)
            leads.append({"id": made["lead_id"], "first": first, "phone": body["phone"],
                          "rating": body.get("rating"), "budget": body.get("budget"),
                          "campaign": arrived_with, "source": names[0]})  # fmt: skip
    repeats = sum(
        api.call("POST", f"{p}/leads", {"source_id": src("WhatsApp", "Instagram"),
                                        "first_name": x["first"], "phone": x["phone"]})["outcome"] == "duplicate"
        for x in leads[:4]
    )  # fmt: skip
    say(
        f"leads: {len(leads)} ({repeats} repeat enquiries matched to their lead, not created again)"
    )

    ids = [x["id"] for x in leads]
    api.call(
        "POST", f"{p}/leads/actions", {"action": "assign", "lead_ids": ids[::3], "owner_id": me_id}
    )
    for status, picks in (("Active", ids[1:30:6]), ("Interested", ids[2:40:7]),
                          ("Requested Callback", ids[5:45:9])):  # fmt: skip
        api.call(
            "POST",
            f"{p}/leads/actions",
            {"action": "set_status", "lead_ids": picks, "status": status},
        )
    api.call("POST", f"{p}/leads/actions", {"action": "set_status", "lead_ids": [ids[7], ids[19], ids[33], ids[41]],
                                            "status": "Lost", "lost_reason": "Bought elsewhere"})  # fmt: skip
    api.call(
        "POST",
        f"{p}/leads/actions",
        {"action": "set_status", "lead_ids": [ids[11], ids[27]], "status": "Junk/Invalid"},
    )

    def visit(lead_id: str, days_ago: int) -> None:
        when = (datetime.now(UTC) - timedelta(days=days_ago)).replace(microsecond=0)
        made = api.call(
            "POST", f"{p}/site-visits", {"lead_id": lead_id, "scheduled_at": when.isoformat()}
        )
        api.call(
            "PATCH",
            f"{p}/site-visits/{made['id']}",
            {"version": made["version"], "status": "completed"},
        )

    for i, lead_id in enumerate(ids[3:24:5]):
        visit(lead_id, 5 + i)

    # --- marketing spend -------------------------------------------------------------------------
    spend = [("Google Ads", "Google Search - 3BHK", "35000.00", 25), ("Google Ads", "Google Search - 3BHK", "28000.00", 12),
             ("Google Ads", "Google Search - 3BHK", "22000.00", 3), ("Events & exhibitions", "Diwali Expo 2026", "120000.00", 18),
             ("Facebook", "Meta Lead Form - Launch", "45000.00", 9), ("Newspaper", None, "30000.00", 15)]  # fmt: skip
    for source_name, spent_on, amount, days_ago in spend:
        body = {"source_id": src(source_name, "Instagram", "Hoardings"),
                "spend_date": str(TODAY - timedelta(days=days_ago)), "amount": amount}  # fmt: skip
        if spent_on:
            body["campaign"] = spent_on
        api.call("POST", f"{p}/marketing/spend", body, {"Idempotency-Key": uuid.uuid4().hex})

    # --- lists -----------------------------------------------------------------------------------
    def make_list(name: str, category: str, description: str, members: list[str]) -> str:
        made = api.call(
            "POST",
            f"{p}/lead-lists",
            {"name": name, "category": category, "description": description},
        )
        if members:
            api.call("POST", f"{p}/lead-lists/{made['id']}/members", {"lead_ids": members})
        return str(made["id"])

    expo = make_list(MARKER_LIST, "event", "Visitors at the HITEX stall, 14-16 Nov",
                     [x["id"] for x in leads if x["campaign"] == "Diwali Expo 2026"] + ids[40:44])  # fmt: skip
    premium = make_list(
        "Premium Investors",
        "vip",
        "Budget of ₹2 Cr or more",
        [x["id"] for x in leads if (x["budget"] or 0) >= 20_000_000],
    )
    partners = make_list(
        "Channel Partner Leads",
        "partner",
        "Brought in by our channel partners",
        [x["id"] for x in leads if x["source"] == "Walk-in & referral"],
    )
    history = make_list(
        "Historical 2025 Database",
        "database",
        "Older enquiries to warm up again",
        [x["id"] for x in leads if x["rating"] == "Cold"],
    )
    reengage = make_list(
        "Re-engagement", "sales", "Leads we could not reach; filled by an automation", []
    )

    # --- segments --------------------------------------------------------------------------------
    def make_segment(name: str, description: str, rules: dict[str, Any]) -> str:
        return str(
            api.call(
                "POST",
                f"{p}/lead-segments",
                {"name": name, "description": description, "rules": rules},
            )["id"]
        )

    hot_1cr = make_segment(
        "Hot leads above ₹1 Cr",
        "Ready buyers with a big budget",
        {"rating": ["Hot"], "budget_min": 10_000_000},
    )
    not_contacted = make_segment(
        "Not contacted yet", "No one has spoken to them", {"status": ["Not Contacted"]}
    )
    for name, description, rules in (
        ("Warm, no site visit yet", "Interested but have not seen the site", {"rating": ["Warm"], "site_visit": "none"}),
        ("Premium budget ₹2 Cr+", "Top of the range", {"budget_min": 20_000_000}),
        ("Qualified leads", "Marked qualified by sales", {"qualification": ["Qualified"]}),
        ("3 BHK buyers within 90 days", "3 BHK, buying in the next three months",
         {"property_types": ["3 BHK"], "purchase_timeline": ["immediate", "30_days", "90_days"]}),
        ("NRI investors", "Buyers living outside India", {"nri": "yes"}),
        ("Hot or big budget", "Either condition is enough", {"match": "any", "rating": ["Hot"], "budget_min": 20_000_000}),
        ("Ready buyers, not lost", "Buying soon or qualified, leaving out lost and junk leads",
         {"match": "any", "purchase_timeline": ["immediate", "30_days"], "qualification": ["Qualified"],
          "exclude": {"status": ["Lost", "Junk/Invalid"]}}),
        ("Villa or 4 BHK in Hyderabad", "A group inside the rules",
         {"cities": ["Hyderabad"], "groups": [{"match": "any", "property_types": ["Villa", "4 BHK"]}]}),
        ("High score (70+)", "The leads most likely to buy", {"score_min": 70}),
    ):  # fmt: skip
        make_segment(name, description, rules)
    say("lists: 5, segments: 11, spend entries: 6, site visits: 5")

    # --- templates and consents ------------------------------------------------------------------
    def template(name: str, channel: str, body: str, subject: str | None = None) -> str:
        payload: dict[str, Any] = {"name": name, "channel": channel, "body": body}
        if subject:
            payload["subject"] = subject
        return str(api.call("POST", f"{p}/message-templates", payload)["id"])

    invite = template("Weekend site visit invite", "whatsapp",
                      "Hi {first_name}, the model flat at {project_name} is open this weekend. "
                      "Reply YES and {owner_name} will book your slot.")  # fmt: skip
    template("Brochure and price list", "email",
             "Hi {first_name},\n\nHere are the brochure, floor plans and current price list for {project_name}."
             "\n\nReply to this email or call {owner_name} to plan a visit.",
             subject="{project_name}: brochure and price list")  # fmt: skip
    template(
        "Site visit reminder",
        "sms",
        "Hi {first_name}, a reminder of your site visit at {project_name} tomorrow. - {owner_name}",
    )
    welcome = template("Welcome", "whatsapp",
                       "Hi {first_name}, thanks for your interest in {project_name}. {owner_name} will call you "
                       "shortly. Reply STOP to opt out.")  # fmt: skip
    nudge = template("No answer yet", "sms",
                     "Hi {first_name}, we tried to reach you about {project_name}. Reply with a good time to "
                     "call. - {owner_name}")  # fmt: skip
    usable = [x["id"] for i, x in enumerate(leads) if i not in (7, 19, 33, 41, 11, 27)]

    def consent(lead_id: str, channel: str, status: str, source: str, note: str) -> None:
        api.call(
            "PUT",
            f"{p}/leads/{lead_id}/consents",
            {"channel": channel, "status": status, "source": source, "note": note},
        )

    for lead_id in rnd.sample(usable, 30):
        consent(lead_id, "whatsapp", "opted_in", "form", "Ticked on the enquiry form")
    for lead_id in rnd.sample(usable, 2):
        consent(lead_id, "whatsapp", "opted_out", "reply", "Asked us to stop")
    for lead_id in rnd.sample(usable, 12):
        consent(lead_id, "call", "opted_in", "form", "OK to call")
    consent(rnd.choice(usable), "email", "opted_out", "manual", "No emails please")
    say("templates: 5, consents: 45")

    # --- campaigns -------------------------------------------------------------------------------
    def campaign(**fields: Any) -> dict[str, Any]:
        return dict(api.call("POST", f"{p}/lead-campaigns", fields))

    def act(c: dict[str, Any], action: str) -> dict[str, Any]:
        return dict(
            api.call(
                "POST",
                f"{p}/lead-campaigns/{c['id']}/actions",
                {"action": action, "version": c["version"]},
            )
        )

    weekend = campaign(
        name="Weekend site visit invitation", kind="engagement", channels=["whatsapp", "ai_calling"],
        objective="15 site visits this weekend", budget=25000,
        start_date=str(TODAY - timedelta(days=3)), end_date=str(TODAY + timedelta(days=4)),
        message="Invite them to the model flat this weekend; book a slot for every YES.",
        audience={"include_lists": [expo], "include_segments": [hot_1cr]},
    )  # fmt: skip
    weekend = act(weekend, "start")
    members = [
        r["id"]
        for r in api.call("GET", f"{p}/leads?limit=100&campaign_id={weekend['id']}")["items"]
    ]
    for lead_id in members[:3]:  # what happened after the invitation went out
        visit(lead_id, 1)
    for lead_id in members[3:5]:
        lead = api.call("GET", f"{p}/leads/{lead_id}")
        api.call(
            "PATCH",
            f"{p}/leads/{lead_id}",
            {"version": lead["version"], "qualification_status": "Qualified"},
        )
    api.call("POST", f"{p}/leads/{members[0]}/convert", {})
    sent = api.call(
        "POST",
        f"{p}/lead-campaigns/{weekend['id']}/send",
        {"channel": "whatsapp", "template_id": invite},
    )
    weekend = api.call("GET", f"{p}/lead-campaigns/{weekend['id']}")
    api.call(
        "PATCH",
        f"{p}/lead-campaigns/{weekend['id']}",
        {"version": weekend["version"], "recorded": {"responded": 7, "actual_spend": "18000"}},
    )
    launch = campaign(
        name="Premium 3 BHK launch", kind="engagement", channels=["whatsapp", "email"],
        objective="Pre-launch price for top budgets", budget=40000,
        start_date=str(TODAY + timedelta(days=7)), end_date=str(TODAY + timedelta(days=21)),
        audience={"include_lists": [premium], "exclude_lists": [partners]},
    )  # fmt: skip
    act(launch, "schedule")
    campaign(name="Call everyone not contacted", kind="engagement", channels=["ai_calling", "phone_call"],
             objective="First call within 48 hours", owner_id=me_id,
             audience={"include_segments": [not_contacted]})  # fmt: skip
    diwali = campaign(name="Diwali Expo 2026", kind="acquisition", channels=["exhibition"],
                      objective="Leads from the HITEX expo stall", budget=150000, tracking_name="Diwali Expo 2026",
                      start_date=str(TODAY - timedelta(days=20)), end_date=str(TODAY - timedelta(days=10)))  # fmt: skip
    act(act(diwali, "start"), "complete")
    act(campaign(name="Google Search - 3BHK", kind="acquisition", channels=["google_ads"],
                 objective="3 BHK searches in Gachibowli and Kondapur", budget=100000,
                 tracking_name="Google Search - 3BHK", start_date=str(TODAY - timedelta(days=30))), "start")  # fmt: skip
    act(campaign(name="Monsoon offer SMS", kind="engagement", channels=["sms"],
                 objective="Old enquiries, monsoon discount", audience={"include_lists": [history]}), "cancel")  # fmt: skip
    say(f"campaigns: 6 (WhatsApp invite sent to {sent['sent_now']} of {len(members)} people; "
        f"the rest have no WhatsApp consent)")  # fmt: skip

    # --- automations -----------------------------------------------------------------------------
    def automation(body: dict[str, Any], switch_on: bool = False) -> dict[str, Any]:
        made = dict(api.call("POST", f"{p}/automations", body))
        if switch_on:
            made = dict(
                api.call(
                    "POST", f"{p}/automations/{made['id']}/activate", {"version": made["version"]}
                )
            )
        return made

    automation({"name": "Welcome new leads on WhatsApp", "description": "The welcome template to every new lead who opted in",
                "trigger_type": "lead_created",
                "actions": [{"type": "send_message", "channel": "whatsapp", "template_id": welcome}]}, switch_on=True)  # fmt: skip
    automation({"name": "Nudge when no response in 24 hours", "description": "An SMS when nobody has answered a new lead",
                "trigger_type": "no_response", "trigger_config": {"hours": 24},
                "actions": [{"type": "send_message", "channel": "sms", "template_id": nudge}]})  # fmt: skip
    automation({"name": "Re-engage after 3 missed calls", "description": "Unreachable leads go to the re-engagement list",
                "trigger_type": "call_attempts", "trigger_config": {"count": 3},
                "actions": [{"type": "add_to_list", "list_id": reengage}, {"type": "set_rating", "rating": "Cold"}]})  # fmt: skip
    hand = automation({"name": "Hand high scorers to sales", "description": "Score 70 or more: an owner and a call task",
                       "trigger_type": "score_reached", "trigger_config": {"min_score": 70}, "include_existing": True,
                       "actions": [{"type": "assign_owner", "user_id": me_id},
                                   {"type": "create_follow_up", "title": "Call this high-scoring lead", "due_in_hours": 4}]},
                      switch_on=True)  # fmt: skip
    ran = api.call("POST", f"{p}/automations/{hand['id']}/run-now", {})
    say(
        f"automations: 4 (2 switched on; 'Hand high scorers to sales' handled {ran['handled']} leads)"
    )
    say(f'Done: open the Campaign page of "{project_name}".')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument(
        "--api", default="http://localhost:8000", help="the running backend (default %(default)s)"
    )
    parser.add_argument(
        "--project", default="my home", help='project to fill (default "%(default)s")'
    )
    parser.add_argument("--email", default="admin@demo.test")
    parser.add_argument("--password", default="Construction-Dev-2026")
    args = parser.parse_args()
    if urlparse(args.api).hostname not in LOCAL_HOSTS:
        sys.exit("Demo data goes only into a backend on this machine (localhost).")
    seed(Api(args.api, args.email, args.password), args.project, random.Random(7))


if __name__ == "__main__":
    main()
