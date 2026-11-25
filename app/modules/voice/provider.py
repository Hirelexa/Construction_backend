"""Small async client for Sarvam outbound calls and analytics."""

import hashlib
import hmac
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx

from app.core.config import Settings
from app.core.errors import AppError
from app.modules.projects.interface import ProjectCallContext

DEFAULT_BASE_URL = "https://apps.sarvam.ai/api"


class SarvamUnavailableError(AppError):
    status_code = 503
    code = "sarvam_not_configured"
    message = "AI calling is not configured."


class SarvamRequestError(Exception):
    def __init__(self, *, uncertain: bool) -> None:
        self.uncertain = uncertain
        super().__init__("Sarvam call request failed.")


class SarvamUpstreamError(AppError):
    status_code = 502
    code = "sarvam_unavailable"
    message = "Sarvam could not start the AI call."


@dataclass(frozen=True)
class SarvamConfig:
    api_key: str
    base_url: str
    org_id: str
    workspace_id: str
    app_id: str
    app_version: int
    connection_id: str
    agent_phone_number: str
    webhook_url: str
    webhook_secret: str


def sarvam_config(settings: Settings) -> SarvamConfig:
    required = {
        "SARVAM_API_KEY": settings.sarvam_api_key.get_secret_value()
        if settings.sarvam_api_key
        else None,
        "SARVAM_ORG_ID": settings.sarvam_org_id,
        "SARVAM_WORKSPACE_ID": settings.sarvam_workspace_id,
        "SARVAM_APP_ID": settings.sarvam_app_id,
        "SARVAM_APP_VERSION": settings.sarvam_app_version,
        "SARVAM_CONNECTION_ID": settings.sarvam_connection_id,
        "SARVAM_AGENT_PHONE_NUMBER": settings.sarvam_agent_phone_number,
        "SARVAM_WEBHOOK_URL": settings.sarvam_webhook_url,
        "SARVAM_WEBHOOK_SECRET": settings.sarvam_webhook_secret.get_secret_value()
        if settings.sarvam_webhook_secret
        else None,
    }
    if any(value is None or value == "" for value in required.values()):
        raise SarvamUnavailableError
    secret = str(required["SARVAM_WEBHOOK_SECRET"])
    if len(secret) < 32:
        raise SarvamUnavailableError("The Sarvam webhook secret must be at least 32 characters.")
    app_version = required["SARVAM_APP_VERSION"]
    if not isinstance(app_version, int):
        raise SarvamUnavailableError
    webhook_parts = urlsplit(str(required["SARVAM_WEBHOOK_URL"]))
    if (
        webhook_parts.scheme != "https"
        or not webhook_parts.netloc
        or webhook_parts.query
        or webhook_parts.fragment
        or webhook_parts.username
        or webhook_parts.password
    ):
        raise SarvamUnavailableError("The Sarvam webhook URL must be an absolute HTTPS URL.")
    return SarvamConfig(
        api_key=str(required["SARVAM_API_KEY"]),
        base_url=(settings.sarvam_base_url or DEFAULT_BASE_URL).rstrip("/"),
        org_id=str(required["SARVAM_ORG_ID"]),
        workspace_id=str(required["SARVAM_WORKSPACE_ID"]),
        app_id=str(required["SARVAM_APP_ID"]),
        app_version=app_version,
        connection_id=str(required["SARVAM_CONNECTION_ID"]),
        agent_phone_number=str(required["SARVAM_AGENT_PHONE_NUMBER"]),
        webhook_url=str(required["SARVAM_WEBHOOK_URL"]),
        webhook_secret=secret,
    )


def webhook_signature(secret: str, call_id: str, organization_id: str, project_id: str) -> str:
    message = f"{call_id}:{organization_id}:{project_id}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def webhook_url(config: SarvamConfig, call_id: str, organization_id: str, project_id: str) -> str:
    parts = urlsplit(config.webhook_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["call_id"] = call_id
    query["organization_id"] = organization_id
    query["project_id"] = project_id
    query["signature"] = webhook_signature(
        config.webhook_secret, call_id, organization_id, project_id
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def time_greeting(now: datetime, timezone: str) -> str:
    hour = now.astimezone(ZoneInfo(timezone)).hour
    if hour < 12:
        return "Good Morning"
    if hour < 17:
        return "Good Afternoon"
    return "Good Evening"


def agent_variables(
    *,
    call_id: str,
    lead_id: str,
    lead_name: str,
    project: ProjectCallContext,
    now: datetime | None = None,
) -> dict[str, str | None]:
    instant = now or datetime.now(UTC)
    return {
        "call_id": call_id,
        "lead_id": lead_id,
        "user_name": lead_name or None,
        "property_viewed": project.name,
        "project_city": project.city,
        "project_location": project.address,
        "time_greeting": time_greeting(instant, project.timezone),
    }


class SarvamClient:
    def __init__(self, settings: Settings) -> None:
        self.config = sarvam_config(settings)

    async def create_outbound_call(
        self,
        *,
        lead_id: str,
        organization_id: str,
        project_id: str,
        phone_number: str,
        call_id: str,
        variables: dict[str, str | None],
    ) -> str:
        config = self.config
        url = (
            f"{config.base_url}/outbounds/v1/orgs/{config.org_id}/"
            f"workspaces/{config.workspace_id}/outbounds"
        )
        body = {
            "app_config": {
                "app_id": config.app_id,
                "app_version": config.app_version,
                "connection_config": {
                    "connection_id": config.connection_id,
                    "agent_phone_number": config.agent_phone_number,
                },
                "agent_variables": variables,
            },
            "user_config": {"user_phone_number": phone_number},
            "webhook_config": {
                "url": webhook_url(config, call_id, organization_id, project_id),
                "metadata": {
                    "call_id": call_id,
                    "organization_id": organization_id,
                    "project_id": project_id,
                },
            },
        }
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(
                    url,
                    json=body,
                    headers={"X-API-Key": config.api_key, "Content-Type": "application/json"},
                )
        except httpx.RequestError as exc:
            raise SarvamRequestError(uncertain=True) from exc
        if not response.is_success:
            raise SarvamRequestError(uncertain=response.status_code >= 500)
        try:
            result: Any = response.json()
        except ValueError as exc:
            raise SarvamRequestError(uncertain=True) from exc
        attempt_id = result.get("attempt_id") if isinstance(result, dict) else None
        if not isinstance(attempt_id, str) or not attempt_id.strip() or len(attempt_id) > 200:
            raise SarvamRequestError(uncertain=True)
        return attempt_id

    async def transcript(self, interaction_id: str) -> Any:
        config = self.config
        url = (
            f"{config.base_url}/analytics/v1/{config.org_id}/{config.workspace_id}/"
            f"{config.app_id}/transcripts/{quote(interaction_id, safe='')}"
        )
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(url, headers={"X-API-Key": config.api_key})
        response.raise_for_status()
        return response.json()
