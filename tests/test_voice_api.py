# ruff: noqa: F811
"""Sarvam lead calls: consent, idempotency, webhook reconciliation and DNC suppression."""

import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ConflictError, UnprocessableError
from app.modules.leads.models import LeadActivity
from app.modules.projects.interface import ProjectCallContext
from app.modules.voice.models import VoiceCall
from app.modules.voice.service import VoiceCallService
from tests.test_inventory_api import ADMIN, api, call, world  # noqa: F401
from tests.test_leads_api import Setup, add, make_project, make_source


class SarvamResponse:
    is_success = True

    @staticmethod
    def json() -> dict[str, str]:
        return {"attempt_id": "sarvam-attempt-1"}


class SarvamClientStub:
    requests: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, *, timeout: float) -> None:
        self.timeout = timeout

    async def __aenter__(self) -> "SarvamClientStub":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def post(
        self, url: str, *, json: dict[str, Any], headers: dict[str, str]
    ) -> SarvamResponse:
        self.requests.append({"url": url, "json": json, "headers": headers})
        return SarvamResponse()


def enable_sarvam(api: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    app = cast(FastAPI, cast(ASGITransport, api._transport).app)
    app.state.settings = get_settings().model_copy(
        update={
            "sarvam_api_key": SecretStr("test-api-key"),
            "sarvam_org_id": "sarvam-org",
            "sarvam_workspace_id": "sarvam-workspace",
            "sarvam_app_id": "construction-app",
            "sarvam_app_version": 1,
            "sarvam_connection_id": "construction-connection",
            "sarvam_agent_phone_number": "+911234567890",
            "sarvam_webhook_url": "https://api.example.test/api/v1/webhooks/sarvam",
            "sarvam_webhook_secret": SecretStr("test-webhook-secret-" + "x" * 40),
        }
    )
    monkeypatch.setattr(VoiceCallService, "_check_call_window", lambda _self, _project: None)
    monkeypatch.setattr("app.modules.voice.provider.httpx.AsyncClient", SarvamClientStub)
    SarvamClientStub.requests.clear()


@pytest.mark.asyncio
async def test_ai_call_is_consent_confirmed_idempotent_and_dnc_suppressed(
    api: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = await make_project(api, "voice-cedar")
    source_id = await make_source(api, "Voice test")
    site = Setup(project_id, source_id)
    _, created = await add(api, site)
    lead_id = str(created["lead_id"])
    enable_sarvam(api, monkeypatch)

    path = site.path(f"/leads/{lead_id}/ai-calls")
    headers = {"Idempotency-Key": "consented-call-attempt-0001"}
    first = await call(api, "POST", path, ADMIN, headers=headers, json={"consent_confirmed": True})
    assert first.status_code == 201, first.text
    call_id = first.json()["id"]
    assert first.json()["status"] == "ringing"
    assert "transcript" not in first.json()
    assert len(SarvamClientStub.requests) == 1
    outbound = SarvamClientStub.requests[0]["json"]
    assert outbound["user_config"]["user_phone_number"] == "+919876543210"
    assert outbound["webhook_config"]["metadata"]["call_id"] == call_id
    callback = outbound["webhook_config"]["url"]

    replay = await call(api, "POST", path, ADMIN, headers=headers, json={"consent_confirmed": True})
    assert replay.status_code == 200
    assert replay.json()["id"] == call_id
    assert len(SarvamClientStub.requests) == 1

    callback_query = parse_qs(urlsplit(callback).query)
    result_payload = {
        "attempt_id": "sarvam-attempt-1",
        "status": "connected",
        "duration": 18.5,
        "final_agent_variables": {
            "lead_disposition": "dnc",
            "call_summary": "Lead requested no further calls.",
            "callback_date": "2099-01-15",
            "callback_time": "10:30",
        },
        "interaction_transcript": [
            {"role": "agent", "en_text": "Hello."},
            {"role": "user", "en_text": "Do not call again."},
        ],
        "webhook_config": outbound["webhook_config"],
    }
    callback_params = {key: values[0] for key, values in callback_query.items()}
    invalid_signature = await api.post(
        "/api/v1/webhooks/sarvam",
        params={**callback_params, "signature": "0" * 64},
        json=result_payload,
    )
    assert invalid_signature.status_code == 403

    webhook = await api.post(
        "/api/v1/webhooks/sarvam",
        params=callback_params,
        json=result_payload,
    )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["matched"] is True
    assert webhook.json()["duplicate"] is False

    repeated_webhook = await api.post(
        "/api/v1/webhooks/sarvam",
        params=callback_params,
        json=result_payload,
    )
    assert repeated_webhook.status_code == 200
    assert repeated_webhook.json()["duplicate"] is True

    # The tenant-bound request persisted exactly one call activity and a durable DNC disposition.
    count = await session.scalar(
        select(func.count()).select_from(VoiceCall).where(VoiceCall.lead_id == lead_id)
    )
    assert count == 1
    saved = await session.scalar(select(VoiceCall).where(VoiceCall.id == uuid.UUID(call_id)))
    assert saved is not None
    assert saved.disposition == "dnc"
    assert saved.transcript == "Agent: Hello.\nCaller: Do not call again."
    assert saved.callback_at is None
    assert saved.qualification.get("callback_date") is None
    activities = await session.scalar(
        select(func.count())
        .select_from(LeadActivity)
        .where(LeadActivity.lead_id == lead_id, LeadActivity.type == "call")
    )
    assert activities == 1

    blocked = await call(
        api,
        "POST",
        path,
        ADMIN,
        headers={"Idempotency-Key": "consented-call-attempt-0002"},
        json={"consent_confirmed": True},
    )
    assert blocked.status_code == 409
    assert len(SarvamClientStub.requests) == 1

    anonymised = await call(
        api,
        "POST",
        site.path("/leads/actions"),
        ADMIN,
        json={"action": "anonymise", "lead_ids": [lead_id]},
    )
    assert anonymised.status_code == 200, anonymised.text
    await session.refresh(saved)
    assert saved.transcript is None
    assert saved.summary is None
    assert saved.qualification == {}
    assert saved.disposition == "dnc"


@pytest.mark.asyncio
async def test_ai_call_requires_explicit_consent(api: AsyncClient) -> None:
    project_id = await make_project(api, "voice-consent")
    source_id = await make_source(api, "Consent test")
    _, created = await add(api, Setup(project_id, source_id))
    response = await call(
        api,
        "POST",
        f"/projects/{project_id}/leads/{created['lead_id']}/ai-calls",
        ADMIN,
        headers={"Idempotency-Key": "consent-required-attempt-0001"},
        json={"consent_confirmed": False},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_ai_call_list_detail_and_guard_branches(
    api: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = await make_project(api, "voice-guards")
    source_id = await make_source(api, "Voice guards")
    site = Setup(project_id, source_id)
    _, created = await add(api, site, phone="+919876543211", email="vguard@example.com")
    lead_id = str(created["lead_id"])
    _, no_phone_created = await add(api, site, phone=None, email="nophone@example.com")
    no_phone_id = str(no_phone_created["lead_id"])
    enable_sarvam(api, monkeypatch)

    # Missing lead returns 404
    missing = await call(
        api,
        "POST",
        site.path(f"/leads/{uuid.uuid4()}/ai-calls"),
        ADMIN,
        headers={"Idempotency-Key": "missing-lead-attempt-0001"},
        json={"consent_confirmed": True},
    )
    assert missing.status_code == 404

    # Lead without a phone returns 422
    no_phone = await call(
        api,
        "POST",
        site.path(f"/leads/{no_phone_id}/ai-calls"),
        ADMIN,
        headers={"Idempotency-Key": "no-phone-attempt-0001"},
        json={"consent_confirmed": True},
    )
    assert no_phone.status_code == 422

    # Start a real call so we can exercise active-call conflict, idempotency hash mismatch, list & get
    path = site.path(f"/leads/{lead_id}/ai-calls")
    started = await call(
        api,
        "POST",
        path,
        ADMIN,
        headers={"Idempotency-Key": "voice-guard-attempt-0001"},
        json={"consent_confirmed": True},
    )
    assert started.status_code == 201, started.text
    call_id = started.json()["id"]

    # Reusing the same Idempotency-Key for a different lead returns 409
    reused_diff = await call(
        api,
        "POST",
        site.path(f"/leads/{lead_id}/ai-calls"),
        ADMIN,
        headers={"Idempotency-Key": "voice-guard-attempt-0001"},
        json={"consent_confirmed": True},
    )
    assert reused_diff.status_code == 200  # same lead replays

    _, other_lead = await add(api, site, phone="+919876543212", email="vguard2@example.com")
    diff_lead = await call(
        api,
        "POST",
        site.path(f"/leads/{other_lead['lead_id']}/ai-calls"),
        ADMIN,
        headers={"Idempotency-Key": "voice-guard-attempt-0001"},
        json={"consent_confirmed": True},
    )
    assert diff_lead.status_code == 409

    # Starting another call while one is still active returns 409
    active_conflict = await call(
        api,
        "POST",
        path,
        ADMIN,
        headers={"Idempotency-Key": "voice-guard-attempt-0002"},
        json={"consent_confirmed": True},
    )
    assert active_conflict.status_code == 409

    # List & Get AI calls
    listed = await call(api, "GET", path, ADMIN)
    assert listed.status_code == 200
    assert [c["id"] for c in listed.json()["items"]] == [call_id]

    detail = await call(api, "GET", f"{path}/{call_id}", ADMIN)
    assert detail.status_code == 200
    assert detail.json()["id"] == call_id

    not_found = await call(api, "GET", f"{path}/{uuid.uuid4()}", ADMIN)
    assert not_found.status_code == 404


def test_ai_call_window_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.voice.service as voice_service_mod

    svc = VoiceCallService(cast(AsyncSession, None), get_settings())
    with pytest.raises(UnprocessableError):
        svc._check_call_window(
            ProjectCallContext(name="P", city=None, address=None, timezone="Bad/Zone")
        )

    class _SundayDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_SundayDatetime":
            return cls(2026, 11, 29, 10, 0, tzinfo=tz or UTC)

    monkeypatch.setattr(voice_service_mod, "datetime", _SundayDatetime)
    with pytest.raises(ConflictError):
        svc._check_call_window(
            ProjectCallContext(name="P", city=None, address=None, timezone="Asia/Kolkata")
        )

    class _WeekdayDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "_WeekdayDatetime":
            return cls(2026, 11, 30, 6, 0, tzinfo=tz or UTC)

    monkeypatch.setattr(voice_service_mod, "datetime", _WeekdayDatetime)
    svc._check_call_window(
        ProjectCallContext(name="P", city=None, address=None, timezone="Asia/Kolkata")
    )


@pytest.mark.asyncio
async def test_ai_call_webhook_fallback_transcript_and_upstream_failure(
    api: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = await make_project(api, "voice-webhook-extra")
    source_id = await make_source(api, "Voice extra")
    site = Setup(project_id, source_id)
    _, created = await add(api, site, phone="+919876543213", email="vextra@example.com")
    lead_id = str(created["lead_id"])
    enable_sarvam(api, monkeypatch)

    path = site.path(f"/leads/{lead_id}/ai-calls")
    first = await call(
        api,
        "POST",
        path,
        ADMIN,
        headers={"Idempotency-Key": "voice-extra-attempt-0001"},
        json={"consent_confirmed": True},
    )
    assert first.status_code == 201, first.text
    call_id = first.json()["id"]
    outbound = SarvamClientStub.requests[0]["json"]
    callback_params = {
        k: v[0] for k, v in parse_qs(urlsplit(outbound["webhook_config"]["url"]).query).items()
    }

    # Metadata mismatch -> 403
    bad_meta = await api.post(
        "/api/v1/webhooks/sarvam",
        params=callback_params,
        json={
            "attempt_id": "sarvam-attempt-1",
            "status": "connected",
            "webhook_config": {"metadata": {"call_id": str(uuid.uuid4())}},
        },
    )
    assert bad_meta.status_code == 403

    # Wrong attempt_id -> 409
    bad_attempt = await api.post(
        "/api/v1/webhooks/sarvam",
        params=callback_params,
        json={"attempt_id": "wrong-attempt", "status": "connected"},
    )
    assert bad_attempt.status_code == 409

    # Transcript fallback when interaction_transcript is omitted
    from app.modules.voice.provider import SarvamClient

    async def _fake_transcript(self: SarvamClient, interaction_id: str) -> dict[str, Any]:
        assert interaction_id == "interaction-42"
        return {
            "messages": [
                {"role": "assistant", "content": "Would you like to book a visit?"},
                {"role": "user", "content": "Yes, please call me back tomorrow."},
            ]
        }

    monkeypatch.setattr(SarvamClient, "transcript", _fake_transcript)

    ok_payload = {
        "attempt_id": "sarvam-attempt-1",
        "status": "connected",
        "duration": 42.0,
        "interaction_id": "interaction-42",
        "final_agent_variables": {
            "lead_disposition": "hot_lead",
            "call_summary": "Interested in 3 BHK",
            "callback_date": "2099-02-01",
            "callback_time": "11:00",
            "site_visit_date": "2099-02-02",
            "site_visit_time": "15:30",
            "site_visit_status": "requested",
            "human_agent_requested": True,
        },
        "webhook_config": outbound["webhook_config"],
    }
    ok_hook = await api.post("/api/v1/webhooks/sarvam", params=callback_params, json=ok_payload)
    assert ok_hook.status_code == 200, ok_hook.text
    assert ok_hook.json()["matched"] is True

    # Conflicting replay webhook payload -> 409
    conflict_hook = await api.post(
        "/api/v1/webhooks/sarvam",
        params=callback_params,
        json={**ok_payload, "duration": 99.0},
    )
    assert conflict_hook.status_code == 409

    detail = await call(api, "GET", f"{path}/{call_id}", ADMIN)
    assert detail.status_code == 200
    assert detail.json()["disposition"] == "hot_lead"
    assert "Would you like to book a visit?" in detail.json()["transcript"]
    assert detail.json()["callback_at"] is not None
    assert detail.json()["site_visit_at"] is not None

    # Upstream error during call initiation marks the call failed and returns 502
    _, third = await add(api, site, phone="+919876543214", email="vfail@example.com")
    third_path = site.path(f"/leads/{third['lead_id']}/ai-calls")

    class _FailResponse:
        is_success = False
        status_code = 400

    class _FailClientStub(SarvamClientStub):
        async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> Any:
            return _FailResponse()

    monkeypatch.setattr("app.modules.voice.provider.httpx.AsyncClient", _FailClientStub)
    failed = await call(
        api,
        "POST",
        third_path,
        ADMIN,
        headers={"Idempotency-Key": "voice-upstream-fail-0001"},
        json={"consent_confirmed": True},
    )
    assert failed.status_code == 502
    failed_list = await call(api, "GET", third_path, ADMIN)
    assert failed_list.json()["items"][0]["status"] == "failed"
