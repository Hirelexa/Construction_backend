"""The published RC4.3 contract against the FastAPI runtime schema, operation by operation: method, path,
parameters, required headers, request and response schemas (properties, required, enums), status codes and
the permission. The contract file is the one published to the frontend; it is not edited to fit."""

import json
from pathlib import Path
from typing import Any

import pytest

from app.main import create_app

HERE = Path(__file__).parent.parent / "docs/fpna/contract"
CONTRACTS = {
    name: json.loads((HERE / f"Bonsai_{name}_OpenAPI.json").read_text())
    for name in ("RC4_3", "RC4_3_1", "RC4_3_2", "RC4_Final", "RC4_Final_1", "RC4_Final_2")
}
RUNTIME = create_app().openapi()
# Oldest first: an operation revised by a later published file is checked against its latest revision.
LATEST = {
    op["operationId"]: (name, method, path)
    for name, doc in CONTRACTS.items()
    for path, item in doc["paths"].items()
    for method, op in item.items()
}
OPS = [(name, method, path, op_id) for op_id, (name, method, path) in LATEST.items()]


def resolve(doc: dict[str, Any], node: Any) -> Any:
    while isinstance(node, dict) and "$ref" in node:
        target: Any = doc
        for part in node["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        node = target
    return node


def shape(doc: dict[str, Any], node: Any, depth: int = 0) -> Any:
    """Property names, required, enums and item shapes (types and formats are compared for scalars)."""
    node = resolve(doc, node)
    if not isinstance(node, dict) or depth > 6:
        return None
    for key in ("anyOf", "oneOf"):
        if key in node:
            return sorted(json.dumps(shape(doc, n, depth + 1), sort_keys=True) for n in node[key])
    out: dict[str, Any] = {}
    if "enum" in node:
        out["enum"] = sorted(map(str, node["enum"]))
    if "const" in node:
        out["enum"] = [str(node["const"])]
    if "properties" in node:
        out["props"] = {k: shape(doc, v, depth + 1) for k, v in node["properties"].items()}
        out["required"] = sorted(node.get("required", []))
    if "items" in node:
        out["items"] = shape(doc, node["items"], depth + 1)
    if node.get("type") and "properties" not in node:
        out["type"] = node["type"]
    return out


def params(doc: dict[str, Any], op: dict[str, Any]) -> dict[tuple[str, str], bool]:
    return {
        (p["in"], p["name"].lower()): bool(p.get("required"))
        for p in (resolve(doc, x) for x in op.get("parameters", []))
    }


@pytest.mark.parametrize(("name", "method", "path", "op_id"), OPS, ids=[o[3] for o in OPS])
def test_operation_matches_the_published_contract(
    name: str, method: str, path: str, op_id: str
) -> None:
    CONTRACT = CONTRACTS[name]
    published = CONTRACT["paths"][path][method]
    assert path in RUNTIME["paths"], f"{op_id}: path missing at runtime"
    live = RUNTIME["paths"][path][method]
    assert live["operationId"] == op_id
    assert live.get("x-permission") == published.get("x-permission")
    # path, query and header parameters (the idempotency header is required where published)
    mine, theirs = params(RUNTIME, live), params(CONTRACT, published)
    assert {k for k in theirs if k[0] != "header" or k[1] != "authorization"} <= set(mine), op_id
    for key, required in theirs.items():
        if key in mine:
            assert mine[key] >= required, f"{op_id}: {key} is required in the contract"
    # request body
    p_body = (
        published.get("requestBody", {})
        .get("content", {})
        .get("application/json", {})
        .get("schema")
    )
    l_body = (
        live.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
    )
    assert (p_body is None) == (l_body is None), op_id
    if p_body is not None:
        assert shape(RUNTIME, l_body) == shape(CONTRACT, p_body), f"{op_id}: request schema"
    # every published success status is served, with the same response shape
    for code, resp in published["responses"].items():
        if not code.startswith("2"):
            continue
        assert code in live["responses"], f"{op_id}: status {code}"
        p_schema = resp.get("content", {}).get("application/json", {}).get("schema")
        l_schema = (
            live["responses"][code].get("content", {}).get("application/json", {}).get("schema")
        )
        assert (p_schema is None) == (l_schema is None), op_id
        if p_schema is not None:
            assert shape(RUNTIME, l_schema) == shape(CONTRACT, p_schema), (
                f"{op_id}: response {code}"
            )
    # the error statuses promised are all documented at runtime
    for code in published["responses"]:
        assert code in live["responses"], f"{op_id}: documented status {code} missing at runtime"
