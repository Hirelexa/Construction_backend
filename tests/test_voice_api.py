# ruff: noqa: F811
"""Sarvam lead calls: consent, idempotency, webhook reconciliation and DNC suppression."""

import uuid
from typing import Any, ClassVar, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.leads.models import LeadActivity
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
