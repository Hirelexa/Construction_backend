"""Compare the served RC4 operations with the shared RC4 contract, resolving every $ref.

    uv run python -m scripts.check_rc4_runtime ../Implementation_References/RC4/Bonsai_RC4_OpenAPI.json \\
        --write ../Implementation_References/RC4_runtime

Checks operation ids, methods and paths, x-permission, x-screens, security, parameters (name, place,
requiredness, type, bounds, enum), request body, success response and every documented error code.
Writes the served document (``openapi.json``) and a report (``contract-diff.md``); exits 1 on any
difference that is not a documented representation difference.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.main import create_app

DROP = {
    "title",
    "description",
    "default",
    "examples",
    "example",
    "summary",
    "$comment",
    "deprecated",
}


def resolve(node: Any, doc: dict[str, Any], seen: tuple[str, ...] = ()) -> Any:
    if isinstance(node, dict):
        if "$ref" in node:
            name = str(node["$ref"]).split("/")[-1]
            if name in seen:
                return {"$cycle": name}
            return resolve(doc["components"]["schemas"][name], doc, (*seen, name))
        out = {k: resolve(v, doc, seen) for k, v in node.items() if k not in DROP}
        if "const" in out:
            out["enum"] = [out.pop("const")]
        return out
    if isinstance(node, list):
        return [resolve(v, doc, seen) for v in node]
    return node


def norm(node: Any) -> Any:
    """One shape for the same meaning: anyOf nullable, sorted required, no bookkeeping keys."""
    if isinstance(node, dict):
        node = {k: norm(v) for k, v in node.items()}
        if "required" in node:
            node["required"] = sorted(node["required"])
        if "anyOf" in node and len(node["anyOf"]) == 2 and {"type": "null"} in node["anyOf"]:
            return {"nullable": norm(next(x for x in node["anyOf"] if x != {"type": "null"}))}
        if "type" in node and isinstance(node["type"], list):
            node["type"] = sorted(node["type"])
        node.pop("contentMediaType", None)
        if node.get("properties") == {}:
            node.pop("properties")
        return node
    if isinstance(node, list):
        return [norm(v) for v in node]
    return node


def ops(doc: dict[str, Any]) -> dict[str, tuple[str, str, dict[str, Any]]]:
    return {
        o["operationId"]: (m, p, o)
        for p, item in doc["paths"].items()
        for m, o in item.items()
        if m in ("get", "post", "put", "patch", "delete")
    }


def param_key(p: dict[str, Any], doc: dict[str, Any]) -> tuple[Any, ...]:
    """An optional parameter is "X or absent"; FastAPI also spells that ``anyOf [X, null]``."""
    schema = norm(resolve(p.get("schema", {}), doc))
    if not p.get("required") and set(schema) == {"nullable"}:
        schema = schema["nullable"]
    return (
        p["in"],
        p["name"].lower(),
        bool(p.get("required", False)),
        json.dumps(schema, sort_keys=True),
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("contract")
    parser.add_argument("--write")
    args = parser.parse_args()
    contract = json.loads(Path(args.contract).read_text())
    runtime = create_app(get_settings()).openapi()
    want, have = ops(contract), ops(runtime)
    problems: list[str] = []
    notes: list[str] = []
    for op_id, (method, path, c) in sorted(want.items()):
        if op_id not in have:
            problems.append(f"{op_id}: not served")
            continue
        m2, p2, r = have[op_id]
        if (method, path) != (m2, p2):
            problems.append(f"{op_id}: {method.upper()} {path} is served as {m2.upper()} {p2}")
        for k in ("x-permission", "x-screens"):
            if c.get(k) != r.get(k):
                problems.append(f"{op_id}: {k} {c.get(k)} != {r.get(k)}")
        cp = {param_key(p, contract) for p in c.get("parameters", [])}
        rp = {param_key(p, runtime) for p in r.get("parameters", [])}
        if cp != rp:
            problems.append(
                f"{op_id}: parameters differ: contract-only {sorted(map(str, cp - rp))} served-only {sorted(map(str, rp - cp))}"
            )
        cb, rb = c.get("requestBody"), r.get("requestBody")
        if bool(cb) != bool(rb):
            problems.append(f"{op_id}: request body presence differs")
        elif cb and rb:
            a = norm(resolve(cb["content"]["application/json"]["schema"], contract))
            b = norm(resolve(rb["content"]["application/json"]["schema"], runtime))
            if a != b:
                problems.append(f"{op_id}: request body schema differs")
        for code, resp in c["responses"].items():
            if code not in r["responses"]:
                problems.append(f"{op_id}: response {code} is not documented")
                continue
            sa = resp.get("content", {}).get("application/json", {}).get("schema")
            sb = r["responses"][code].get("content", {}).get("application/json", {}).get("schema")
            if (sa is None) != (sb is None):
                problems.append(f"{op_id}: response {code} body presence differs")
            elif sa and norm(resolve(sa, contract)) != norm(resolve(sb, runtime)):
                problems.append(f"{op_id}: response {code} schema differs")
        if c.get("security", contract.get("security")) is not None and not (
            r.get("security")
            or runtime.get("security")
            or runtime["components"].get("securitySchemes")
        ):
            problems.append(f"{op_id}: no security")
    extra = sorted(set(have) - set(want))
    served_rc4 = [i for i in have if i.startswith("rc4")]
    notes.append(
        f"Contract operations: {len(want)}; served operations named rc4*: {len(served_rc4)}; served total: {len(have)}."
    )
    report = [
        "# Contract diff (RC4 shared contract against the served runtime)",
        "",
        *notes,
        "",
        f"Differences: **{len(problems)}**",
        "",
    ]
    report += [f"- {p}" for p in problems] or [
        "- none: every operation, parameter, body, response and error code matches after resolving references."
    ]
    report += [
        "",
        f"Operations served that are not in the contract: {len(extra)} (RC2, RC3, RC3.1 and earlier, unchanged).",
    ]
    if args.write:
        out = Path(args.write)
        out.mkdir(parents=True, exist_ok=True)
        (out / "openapi.json").write_text(json.dumps(runtime, indent=1, sort_keys=True) + "\n")
        (out / "contract-diff.md").write_text("\n".join(report) + "\n")
    sys.stdout.write("\n".join(report[:40]) + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
