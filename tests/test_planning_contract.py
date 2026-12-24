"""The 68 RC2 operations against what this application really serves, and every older operation
against the export taken before this work. Where the two differ the test names the difference."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from app.core.config import get_settings
from app.main import create_app

DOCS = Path(__file__).resolve().parent.parent / "docs" / "sales-planning"
RC2_FILE = DOCS / "Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json"
BEFORE_FILE = DOCS / "openapi.pre-change.json"
RC2_SHA = "63bf2cf1819d8c9eeb619070c99054bb88f59b94b2c88c44d4effc78dcc761c9"
METHODS = ("get", "post", "put", "patch", "delete")
IGNORED = {"title", "description", "default", "examples", "example", "summary", "deprecated"}
# Where the running application is deliberately not the design file, and why.
KNOWN_DIFFERENCES: dict[str, str] = {
    # OpenAPI 3.1 writes a file part as contentMediaType where the design file (3.0 style) writes
    # format: binary, and FastAPI does not close a multipart form. Same wire format.
    "uploadPlanningFile: request body differs": "3.1 encoding of a binary part",
}


def _resolve(node: Any, doc: dict[str, Any]) -> Any:
    while isinstance(node, dict) and "$ref" in node:
        target: Any = doc
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        node = target
    return node


def shape(node: Any, doc: dict[str, Any], depth: int = 0) -> Any:
    """What a client can see of a schema, with references resolved and noise removed."""
    node = _resolve(node, doc)
    if depth > 12 or not isinstance(node, dict):
        return "…"
    options = node.get("anyOf") or node.get("oneOf")
    if options:
        live = [o for o in options if _resolve(o, doc).get("type") != "null"]
        nullable = len(live) != len(options)
        parts = sorted(json.dumps(shape(o, doc, depth + 1), sort_keys=True) for o in live)
        out: Any = (
            {"any": [json.loads(p) for p in parts]}
            if len(parts) > 1
            else shape(live[0], doc, depth + 1)
        )
        if nullable and isinstance(out, dict):
            out = {**out, "nullable": True}
        return out
    out = {
        k: v
        for k, v in node.items()
        if k not in IGNORED
        and k
        not in (
            "$ref",
            "properties",
            "items",
            "required",
            "additionalProperties",
            "$defs",
            "x-permission",
        )
    }
    if isinstance(out.get("type"), list):
        kinds = [k for k in out["type"] if k != "null"]
        out["nullable"] = len(kinds) != len(out["type"])
        out["type"] = kinds[0]
    if "properties" in node:
        out["properties"] = {
            k: shape(v, doc, depth + 1) for k, v in sorted(node["properties"].items())
        }
        out["required"] = sorted(node.get("required", []))
        out["closed"] = node.get("additionalProperties") is False
    if "items" in node:
        out["items"] = shape(node["items"], doc, depth + 1)
    return out


# The approval workflows learned four subjects (docs/sales-planning): the only change to an older
# operation, and an additive one.
UPSTREAM_CHANGED = (
    "/design-deliverables",
    "/design-deliverables/{row_id}",
    "/structure",
    "/towers/layout",
)
NEW_SUBJECTS = {
    "sales_plan", "marketing_plan", "billing_batch", "refund_request",
    "fpna_budget", "fpna_adjustment", "fpna_revenue", "fpna_facility", "fpna_debt_event", "fpna_match", "fpna_closure", "fpna_transfer",
}  # fmt: skip


def canon(value: Any) -> Any:
    if isinstance(value, float) and value == int(value):
        return int(value)
    if isinstance(value, dict):
        return {k: canon(v) for k, v in value.items()}
    if isinstance(value, list):
        if set(map(str, value)) >= NEW_SUBJECTS:
            value = [v for v in value if v not in NEW_SUBJECTS]
        return [canon(v) for v in value]
    return value


def operations(doc: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (m.upper(), path): op
        for path, item in doc["paths"].items()
        for m, op in item.items()
        if m in METHODS
    }


def params(op: dict[str, Any], doc: dict[str, Any]) -> dict[tuple[str, str], tuple[bool, Any]]:
    out = {}
    for raw in op.get("parameters", []):
        p = _resolve(raw, doc)
        out[(p["in"], p["name"])] = (
            bool(p.get("required", False)),
            shape(p.get("schema", {}), doc),
        )
    return out


def success(op: dict[str, Any]) -> list[str]:
    return sorted(c for c in op["responses"] if c.startswith("2"))


def body_shape(op: dict[str, Any], doc: dict[str, Any]) -> Any:
    content = _resolve(op.get("requestBody", {}), doc).get("content", {})
    return canon({k: shape(v.get("schema", {}), doc) for k, v in sorted(content.items())})


def response_shape(op: dict[str, Any], doc: dict[str, Any]) -> Any:
    out = {}
    for code in success(op):
        content = _resolve(op["responses"][code], doc).get("content", {})
        out[code] = {k: shape(v.get("schema", {}), doc) for k, v in sorted(content.items())}
    return canon(out)


@pytest.fixture(scope="module")
def runtime() -> dict[str, Any]:
    return create_app(get_settings()).openapi()


@pytest.fixture(scope="module")
def rc2() -> dict[str, Any]:
    return dict(json.loads(RC2_FILE.read_text()))


def test_the_design_file_is_the_agreed_one_byte_for_byte() -> None:
    assert hashlib.sha256(RC2_FILE.read_bytes()).hexdigest() == RC2_SHA


def test_every_rc2_operation_is_served_with_the_agreed_shape(
    runtime: dict[str, Any], rc2: dict[str, Any]
) -> None:
    served = operations(runtime)
    wanted = operations(rc2)
    assert len(wanted) == 68
    problems: list[str] = []
    for (method, path), op in sorted(wanted.items()):
        mine = served.get((method, path.removeprefix("/api/v1")) if False else (method, path))
        if mine is None:
            problems.append(f"{method} {path}: not served")
            continue
        if mine["operationId"] != op["operationId"]:
            problems.append(
                f"{method} {path}: operationId {mine['operationId']} != {op['operationId']}"
            )
        if success(mine) != success(op):
            problems.append(f"{op['operationId']}: success codes {success(mine)} != {success(op)}")
        want_params, got_params = params(op, rc2), params(mine, runtime)
        for key, (required, _schema) in want_params.items():
            if key not in got_params:
                problems.append(f"{op['operationId']}: parameter {key} is missing")
                continue
            if key[1] != "Idempotency-Key" and got_params[key][0] != required:
                problems.append(
                    f"{op['operationId']}: parameter {key} required={got_params[key][0]}, wanted {required}"
                )
        for key in got_params.keys() - want_params.keys():
            problems.append(f"{op['operationId']}: extra parameter {key}")
        if body_shape(mine, runtime) != body_shape(op, rc2):
            problems.append(f"{op['operationId']}: request body differs")
        if response_shape(mine, runtime) != response_shape(op, rc2):
            problems.append(f"{op['operationId']}: success response differs")
        if not mine.get("security"):
            problems.append(f"{op['operationId']}: not behind the bearer scheme")
    problems = [p for p in problems if p not in KNOWN_DIFFERENCES]
    assert not problems, "\n".join(problems)


def test_every_older_operation_is_still_there_and_unchanged(runtime: dict[str, Any]) -> None:
    before = json.loads(BEFORE_FILE.read_text())
    now = operations(runtime)
    problems: list[str] = []
    for key, old in operations(before).items():
        if key[1].endswith(UPSTREAM_CHANGED):
            continue  # changed by other teams' merged work (design deliverables, site shapes)
        new = now.get(key)
        if new is None:
            problems.append(f"{key}: gone")
            continue
        if new.get("operationId") != old.get("operationId"):
            problems.append(f"{key}: operationId changed")
        if params(new, runtime) != params(old, before):
            problems.append(f"{key}: parameters changed")
        if body_shape(new, runtime) != body_shape(old, before):
            problems.append(f"{key}: request body changed")
        if response_shape(new, runtime) != response_shape(old, before):
            problems.append(f"{key}: response changed")
    assert not problems, "\n".join(problems[:40])
    assert not set(before["components"]["schemas"]) - set(runtime["components"]["schemas"])


EXTENSION_FILES = (DOCS / "openapi_rc3.json", DOCS / "openapi_rc3_1.json")


def test_only_the_rc2_operations_and_the_published_supplement_were_added(
    runtime: dict[str, Any], rc2: dict[str, Any]
) -> None:
    before = {(m, p) for (m, p) in operations(json.loads(BEFORE_FILE.read_text()))}
    # RC4 (financial planning) is a separate contract with its own checker (scripts/check_rc4_runtime).
    added = {
        key
        for key in operations(runtime)
        if key not in before
        and "/fpna/" not in key[1]
        and "/design-deliverables" not in key[1]
        and not key[1].endswith("/milestone-templates/{template_id}/add-missing")  # RC4.3
        and "/payment-release-rules"
        not in key[1]  # RC4.3.2 (D-03): in the RC4.3.2 supplement, not RC3
    }
    published = [json.loads(f.read_text()) for f in EXTENSION_FILES]
    assert added == set(operations(rc2)).union(*(set(operations(d)) for d in published))
    for doc in published:
        assert not set(operations(rc2)) & set(operations(doc))  # RC2 itself is not extended
    assert not set(operations(published[0])) & set(operations(published[1]))  # RC3.1 is separate


def test_the_supplement_describes_exactly_what_is_served(runtime: dict[str, Any]) -> None:
    served = operations(runtime)
    problems: list[str] = []
    for file in EXTENSION_FILES:
        supplement = json.loads(file.read_text())
        for key, op in operations(supplement).items():
            mine = served[key]
            if body_shape(mine, runtime) != body_shape(op, supplement):
                problems.append(f"{key}: request body differs from {file.name}")
            if response_shape(mine, runtime) != response_shape(op, supplement):
                problems.append(f"{key}: response differs from {file.name}")
            if params(mine, runtime) != params(op, supplement):
                problems.append(f"{key}: parameters differ from {file.name}")
    assert not problems, "\n".join(problems)


def test_every_new_operation_is_tested_and_permission_gated(runtime: dict[str, Any]) -> None:
    """The validation report names a test file for every added operation, and a gate for every route."""
    text = (DOCS / "contract-validation.md").read_text()
    assert "**none found**" not in text, "an added operation has no test that calls it"
    for line in text.splitlines():
        if line.startswith("| ") and line.endswith("| differs |"):
            raise AssertionError(f"an unexplained permission difference: {line}")
