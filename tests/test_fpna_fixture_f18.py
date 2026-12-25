# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F18: the optional insight provider, with fake providers injected by the tests only. No live provider is
configured or integrated (an external dependency); with none, and whenever a fake one fails, times out,
answers malformed text or does not name itself, the finding is the rules' own and says so
(``generated_by = rules``, ``model_version = rules-1``). A fake answer is never shown as a live model's:
it carries the fake's own declared version."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.fpna import insight_provider as ip
from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN

EVIDENCE = [
    {"metric": "peak_gap", "value": "100.00", "unit": "INR", "source": {"reference": "secret name"}}
]


class Fake:
    """A provider double: answers ``answer``, raises it when it is an exception, or sleeps."""

    def __init__(self, answer: Any, version: Any = "fake-provider-1", sleep: float = 0.0) -> None:
        self.answer, self.version, self.sleep = answer, version, sleep
        self.seen: list[tuple[str, list[dict[str, str]]]] = []

    async def reword(self, kind: str, figures: list[dict[str, str]]) -> Any:
        import asyncio

        self.seen.append((kind, figures))
        if self.sleep:
            await asyncio.sleep(self.sleep)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(ip, "TIMEOUT_SECONDS", 0.05)
    yield ip.set_provider
    ip.set_provider(None)


def test_no_live_provider_is_configured() -> None:
    """The external dependency: nothing in the settings names a model provider, and none is set."""
    assert ip.configured() is False
    names = {n.lower() for n in type(get_settings()).model_fields}
    assert not any(
        w in n for n in names for w in ("insight", "llm", "openai", "anthropic", "model_provider")
    )


@pytest.mark.parametrize(
    ("fake", "note"),
    [
        (None, None),  # disabled: rules only, no note needed
        (Fake(RuntimeError("down")), ip.UNAVAILABLE.format(why="failed")),
        (Fake("late", sleep=1.0), ip.UNAVAILABLE.format(why="timed out")),
        (Fake({"text": "not a string"}), ip.MALFORMED),
        (Fake(12345), ip.MALFORMED),
        (Fake("fine words", version=None), ip.MALFORMED),  # does not say which model it is
        (Fake("fine words", version="  "), ip.MALFORMED),
        (Fake("   \x07\x00  "), ip.EMPTY),
        (Fake(None), ip.EMPTY),
    ],
)
async def test_every_fallback_is_the_rules_and_says_so(
    provider: Any, fake: Any, note: str | None
) -> None:
    provider(fake)
    assert await ip.reword("shortage", EVIDENCE) == (None, None, note)
    if note:
        assert "deterministic rules only" in note


async def test_a_well_formed_fake_answer_is_cleaned_bounded_and_names_the_fake(
    provider: Any,
) -> None:
    fake = Fake("Cash dips.\x07 " + "x" * 900)
    provider(fake)
    text, version, note = await ip.reword("shortage", EVIDENCE)
    assert note is None
    assert version == "fake-provider-1"
    assert text is not None
    assert "\x07" not in text
    assert len(text) == ip.MAX_TEXT
    # only typed figures reach it: never the record's reference text
    assert fake.seen == [
        ("shortage", [{"metric": "peak_gap", "value": "100.00", "unit": "INR", "period": ""}])
    ]


async def test_api_insights_identify_their_source_for_disabled_malformed_and_fake_providers(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, provider: Any
) -> None:
    from tests.test_fpna_treasury_api import cash, nxt, run_forecast

    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await cash(session, app_role, ids, "spend", "out", "8000000.00", nxt(1), hint="contractor")
    fc = await run_forecast(api, session, app_role, ids, reserve="900000000.00")
    body = {"forecast_id": fc["id"], "month": f"{fp.FY:%Y-%m}"}

    def figures(items: list[dict[str, Any]]) -> list[list[tuple[str, str]]]:
        return [[(e["metric"], e["value"]) for e in i["evidence"]] for i in items]

    async def analyse() -> list[dict[str, Any]]:
        await fp.sql(
            session, app_role, "delete from fpna_insights where project_id = :p", p=fin.project
        )
        return list((await fp.post(api, fin, "/insights/analyse", ADMIN, body))["items"])

    provider(None)  # disabled
    plain = await analyse()
    assert plain
    assert {(i["generated_by"], i["model_version"]) for i in plain} == {("rules", "rules-1")}
    provider(Fake(["malformed"]))
    bad = await analyse()
    assert {(i["generated_by"], i["model_version"]) for i in bad} == {("rules", "rules-1")}
    assert all(ip.MALFORMED in i["limitations"] for i in bad)
    assert figures(bad) == figures(plain)  # the figures are the rules'
    provider(Fake("Reworded (fake)."))
    worded = await analyse()
    assert {(i["generated_by"], i["model_version"]) for i in worded} == {
        ("model", "fake-provider-1")
    }
    assert figures(worded) == figures(plain)
