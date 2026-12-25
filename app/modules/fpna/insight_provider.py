"""The optional model provider behind financial insights (F18).

**No provider is configured or integrated.** The insight rules are deterministic and are always what
decides what is found, with which figures and evidence. A provider, if one is ever configured, may only
*reword* a finding: it is handed the kind and the typed figures of the finding (never a record's own text,
names, references, bank details or any other project's data), its answer is stored as plain text (never
parsed, never followed as an instruction) and is shortened and cleaned. If it is slow, raises, or answers
nothing, the rules' own wording stands and the finding says the provider was unavailable. A provider can
never add evidence, change a figure, a suggestion or a status, or start anything.

Tests use controlled doubles through ``set_provider``; this module holds no provider code and makes no
network call.
"""

import asyncio
import re
from typing import Any, Protocol

TIMEOUT_SECONDS = 5.0
MAX_TEXT = 500
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# What a finding says when a configured provider could not be used: it is then the rules' alone, and
# says so (``generated_by = rules``). Each names the deterministic source.
UNAVAILABLE = "The model provider was unavailable ({why}); these are the deterministic rules only."
MALFORMED = "The model provider gave a malformed answer; these are the deterministic rules only."
EMPTY = "The model provider gave no wording; these are the deterministic rules only."


class InsightProvider(Protocol):
    version: str

    async def reword(self, kind: str, figures: list[dict[str, str]]) -> str | None: ...


_provider: InsightProvider | None = None


def set_provider(provider: InsightProvider | None) -> None:
    global _provider
    _provider = provider


def configured() -> bool:
    return _provider is not None


def _clean(text: str) -> str:
    return _CONTROL.sub("", text).strip()[:MAX_TEXT]


async def reword(
    kind: str, evidence: list[dict[str, Any]]
) -> tuple[str | None, str | None, str | None]:
    """(text, provider version, note). The note is set when a configured provider could not be used."""
    if _provider is None:
        return None, None, None
    figures = [
        {
            "metric": str(e["metric"]),
            "value": str(e["value"]),
            "unit": str(e["unit"]),
            "period": str(e.get("period", "")),
        }
        for e in evidence
    ]  # numbers and labels only
    try:
        answer = await asyncio.wait_for(_provider.reword(kind, figures), timeout=TIMEOUT_SECONDS)
    except TimeoutError:
        return None, None, UNAVAILABLE.format(why="timed out")
    except Exception:  # any failure of the provider: the rules stand
        return None, None, UNAVAILABLE.format(why="failed")
    if answer is None:
        return None, None, EMPTY
    version = getattr(_provider, "version", None)
    if not isinstance(answer, str) or not isinstance(version, str) or not version.strip():
        # malformed: not text, or a provider that does not say which model it is (never shown as one)
        return None, None, MALFORMED
    if not _clean(answer):
        return None, None, EMPTY
    return _clean(answer), _clean(version)[:80], None
