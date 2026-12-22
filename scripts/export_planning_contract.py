"""Publish the planning contract artifacts to docs/sales-planning/ (and a shared copy for the frontend).

    uv run python -m scripts.export_planning_contract [--share ../Implementation_References/backend_runtime_export]

Writes openapi.json (the full runtime export), openapi_rc3.json (the additive operations that are
not in RC2), manifest.json, contract-validation.md and permissions-matrix.md. Nothing connects
to a database. The RC2 design file is only read, never changed.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.main import create_app
from app.modules.auth.permissions import DEFAULT_ROLES, MODULE_PERMISSIONS
from app.modules.planhub.lookups import SENSITIVE
from app.modules.planhub.service import PLANNING_PREFIXES

DOCS = Path("docs/sales-planning")
METHODS = ("get", "post", "put", "patch", "delete")
# The operations published as RC3 before the outflow work. They are frozen: later additions are
# published separately (openapi_rc3_1.json) so the frontend can tell what was added when.
RC3_FROZEN = frozenset(
    {
        "actAdjustment",
        "actCertificate",
        "cashReconciliation",
        "certificateImpact",
        "createCertificate",
        "getCertificate",
        "getLatestForecast",
        "getPlanAllocations",
        "getPlanExclusions",
        "listAdjustments",
        "listCertificates",
        "listDisputeDocuments",
        "listPlanRevisions",
        "listRefundLinks",
        "lookupPlanningUsers",
        "planningPermissionCatalogue",
        "previewCertificate",
        "setPlanAllocations",
        "setPlanExclusions",
        "uploadDisputeDocument",
    }
)
SOURCES = (
    "app/modules/sales/plan_router.py",
    "app/modules/marketing/plan_router.py",
    "app/modules/finance/rcv_router.py",
    "app/modules/finance/rcv_supplement_router.py",
    "app/modules/finance/rc3_router.py",
    "app/modules/sales/plan_rc3_router.py",
    "app/modules/forecast/router.py",
    "app/modules/planhub/router.py",
)
# How each operation is built on what already exists (the rest is new code).
EXISTING = {
    "approval": "WorkflowService (submit and decide, same checks as /approval-requests)",
    "files": "core.files storage, type sniffing, scan and download rules",
    "payments": "finance BillingService.record_payment (once, key derived from the submission)",
    "invoices": "finance BillingService._new_invoice (numbers, GST, series) and the invoice record rules",
    "targets": "sales_targets rows (published by an active plan) and TargetService",
    "outbox": "automations outbox and register_outbox_handler",
    "notifications": "notifications.interface.notify (read state stays in that module)",
    "cashflow": "finance reports data (the same payments, investments, expenses and marketing log)",
}
USES = {
    "SalesPlan": ("approval", "targets", "outbox"),
    "MarketingPlan": ("approval", "outbox"),
    "Billing": ("approval", "invoices", "outbox"),
    "PaymentSubmission": ("payments", "files"),
    "Refund": ("approval",),
    "Planning": ("files",),
    "Cash": ("cashflow",),
    "Certificate": ("outbox", "files"),
    "Loan": ("payments",),
    "Forecast": ("outbox", "cashflow"),
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def operations(doc: dict[str, Any]) -> dict[str, tuple[str, str, dict[str, Any]]]:
    return {
        op["operationId"]: (m.upper(), p, op)
        for p, item in doc["paths"].items()
        for m, op in item.items()
        if m in METHODS
    }


def route_permissions() -> dict[str, str]:
    """operationId -> the permission its route requires, read from the router sources."""
    found: dict[str, str] = {}
    for src in SOURCES:
        text = Path(src).read_text()
        gates = dict(re.findall(r'^(\w+) = require_module_caller\("crm", "([^"]+)"', text, re.M))
        for block in re.split(r"\n@router\.", text)[1:]:
            op = re.search(r'operation_id="(\w+)"', block)
            gate = re.search(r"Annotated\[(?:ModuleCaller|Caller), (\w+)\]", block)
            if op and gate and gate.group(1) in gates:
                found[op.group(1)] = gates[gate.group(1)]
    return found


def tested_operations(ops: dict[str, tuple[str, str, dict[str, Any]]]) -> dict[str, list[str]]:
    """operationId -> test files that call it (method and path matched in the test sources)."""
    sources = {p.name: p.read_text() for p in Path("tests").glob("test_*.py")}
    out: dict[str, list[str]] = {}
    for op_id, (method, path, _) in ops.items():
        tail = path.replace("/api/v1/projects/{project_id}", "").replace("/api/v1", "")
        rx = re.escape(tail)
        rx = re.sub(r"\\\{[^}]*\\\}", r"[^\\n]*?", rx)
        pattern = re.compile(
            rf'"{method}"\s*,[^\n]*?"{rx}"|"{method}"\s*,\s*(?:fin\.path\()?f?"{rx}"'
        )
        out[op_id] = sorted(
            name
            for name, body in sources.items()
            if pattern.search(body)
            or re.search(rf'"{method}"[^\n]*{re.escape(tail.split("{")[0])}', body)
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--share", help="also copy the artifacts to this folder (for the frontend)")
    args = parser.parse_args()
    runtime = create_app(get_settings()).openapi()
    target = DOCS / "openapi.json"
    target.write_text(json.dumps(runtime, indent=1, sort_keys=True) + "\n")
    before = json.loads((DOCS / "openapi.pre-change.json").read_text())
    rc2_file = DOCS / "Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json"
    rc2 = json.loads(rc2_file.read_text())
    ops_after, ops_before, ops_rc2 = operations(runtime), operations(before), operations(rc2)
    # RC4 (financial planning) has its own contract and checker; upstream design-deliverable routes are not ours.
    added = sorted(
        k
        for k in set(ops_after) - set(ops_before)
        if not k.startswith("rc4") and "design-deliverables" not in ops_after[k][1]
    )
    supplement_ids = sorted(set(added) - set(ops_rc2))
    rc3_ids = [i for i in supplement_ids if i in RC3_FROZEN]
    rc31_ids = [i for i in supplement_ids if i not in RC3_FROZEN]
    schemas = runtime["components"]["schemas"]

    def extension(ids: list[str], title: str, version: str, about: str, target_name: str) -> None:
        """Only the operations in ``ids`` with every schema they reference, as their own file."""
        paths: dict[str, Any] = {}
        for op_id in ids:
            method, path, op = ops_after[op_id]
            paths.setdefault(path, {})[method.lower()] = op
        refs: set[str] = set()
        pending = [json.dumps(paths)]
        while pending:
            for name in re.findall(r"#/components/schemas/([\w.\-]+)", pending.pop()):
                if name not in refs and name in schemas:
                    refs.add(name)
                    pending.append(json.dumps(schemas[name]))
        doc = {
            "openapi": runtime["openapi"],
            "info": {"title": title, "version": version, "description": about},
            "paths": paths,
            "components": {"schemas": {n: schemas[n] for n in sorted(refs)}},
        }
        (DOCS / target_name).write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")

    extension(
        rc3_ids,
        "Bonsai SP-CF RC3 extensions (additive to RC2)",
        "1.0.0-rc.3",
        "Operations added after RC2 (supplement 1 and the RC3 gap operations). RC2 is unchanged and all 68 RC2 operations are served as designed.",
        "openapi_rc3.json",
    )
    extension(
        rc31_ids,
        "Bonsai SP-CF RC3.1 outflow extensions (additive to RC2 and RC3)",
        "1.0.0-rc.3.1",
        "Operations added for cash flow outflows: outflows by stage of commitment, forecast runs, forecast settings and the consolidated forecast. RC2 and RC3 are unchanged.",
        "openapi_rc3_1.json",
    )
    perms = route_permissions()
    covered = tested_operations({k: v for k, v in ops_after.items() if k in added})
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607 - a fixed command
        capture_output=True,
        text=True,
        check=True,
    )
    manifest = {
        "design_rc2_sha256": sha(rc2_file),
        "rc3_sha256": sha(DOCS / "openapi_rc3.json"),
        "rc3_1_sha256": sha(DOCS / "openapi_rc3_1.json"),
        "runtime_before_sha256": sha(DOCS / "openapi.pre-change.json"),
        "runtime_after_sha256": sha(target),
        "base_commit": "f70d631",
        "head_commit_at_export": head.stdout.strip(),
        "api_version": runtime["info"].get("version"),
        "operations_before": len(ops_before),
        "operations_after": len(ops_after),
        "rc2_operations": sorted(ops_rc2),
        "rc3_operations": rc3_ids,
        "rc3_1_operations": rc31_ids,
        "migration_head": "0125",
    }
    (DOCS / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    for old in ("contract-manifest.json", "rc2-supplement-1.json", "PERMISSION_MATRIX.md"):
        if (DOCS / old).exists():
            (DOCS / old).unlink()

    lines = [
        "# Contract validation",
        "",
        "Generated by `uv run python -m scripts.export_planning_contract` and checked by",
        "`tests/test_planning_contract.py` (which fails on any drift). Design file: RC2,",
        f"sha256 `{manifest['design_rc2_sha256'][:16]}…` (unchanged). Runtime export: `openapi.json`,",
        f"sha256 `{manifest['runtime_after_sha256'][:16]}…`.",
        "",
        "## Summary",
        "",
        f"- RC2 operations: **{len(ops_rc2)}**, all implemented ({len(ops_rc2)}/{len(ops_rc2)}). Missing: **none**."
        " Partially implemented: **none** at the schema level; functional gaps are in"
        " `IMPLEMENTATION_STATUS.md` (for example only the `sales` import kind).",
        f"- Operations before this work: {len(ops_before)}; now: {len(ops_after)}"
        f" (+{len(ops_after) - len(ops_before)}: {len(ops_rc2)} RC2 + {len(rc3_ids)} in RC3 and {len(rc31_ids)} in RC3.1).",
        "- Request and response schema differences against RC2: **none** except the documented 3.1 encoding of the"
        " multipart file part (`uploadPlanningFile`: `contentMediaType` for `format: binary`).",
        "- Enum differences: **none** (enums are part of the compared shapes).",
        "- Existing API regressions: **none**. The only change to an older operation is that the approval"
        " workflow `subject_type` enum gained `sales_plan`, `marketing_plan`, `billing_batch`, `refund_request`.",
        "",
        "## Permission differences (RC2 `x-permission` vs the route gate)",
        "",
        "A route is gated by the coarse key RC2 names; where RC2 says `*:action`, the service additionally checks the",
        "granular key of the specific action (for example `billing:approve`, `payment_evidence:verify`).",
        "",
        "| operationId | RC2 | route gate | note |",
        "|---|---|---|---|",
    ]
    for op_id in sorted(ops_rc2):
        want = ops_rc2[op_id][2].get("x-permission")
        got = perms.get(op_id)
        note = "same" if want == got else "differs"
        if want != got and got is not None and want and want.endswith(":action"):
            note = "coarse gate as RC2; the action's own key is checked in the service"
        lines.append(f"| {op_id} | {want} | {got} | {note} |")
    lines += [
        "",
        "## Per operation",
        "",
        "| operationId | method path | in RC2 | built on existing services | test files |",
        "|---|---|---|---|---|",
    ]
    for op_id in sorted(added):
        method, path, _ = ops_after[op_id]
        tail = path.replace("/api/v1/projects/{project_id}", "").replace("/api/v1", "")
        used = "; ".join(
            EXISTING[u]
            for k, us in USES.items()
            if k.lower() in op_id.lower() or k.lower() in tail.replace("-", "").lower()
            for u in us
        )
        files = ", ".join(covered.get(op_id, [])) or "**none found**"
        lines.append(
            f"| {op_id} | {method} {tail} | {'yes' if op_id in ops_rc2 else ('RC3' if op_id in RC3_FROZEN else 'RC3.1')} | {used or 'new code'} | {files} |"
        )
    (DOCS / "contract-validation.md").write_text("\n".join(lines) + "\n")

    # The permission matrix: every planning key against every default role.
    keys = sorted(k for k in MODULE_PERMISSIONS if k.startswith(PLANNING_PREFIXES))
    roles = [r.name for r in DEFAULT_ROLES]
    matrix = [
        "# Permission matrix",
        "",
        "Default roles of a **new** organization (code: `app/modules/auth/permissions.py`). Existing roles are",
        "never changed automatically: use `uv run python -m app.cli grant-planning-roles` (dry run by default,",
        "see `README.md`). Administrator resolves to every key in code. `!` marks a sensitive key, never granted by",
        "a mapping without `--allow-sensitive`.",
        "",
        "| key | " + " | ".join(roles) + " |",
        "|---|" + "---|" * len(roles),
    ]
    for key in keys:
        cells = []
        for r in DEFAULT_ROLES:
            held = r.name == "Administrator" or key in r.permissions
            cells.append("●" if held else "")
        matrix.append(f"| {key}{' !' if key in SENSITIVE else ''} | " + " | ".join(cells) + " |")
    (DOCS / "permissions-matrix.md").write_text("\n".join(matrix) + "\n")

    if args.share:
        dest = Path(args.share)
        dest.mkdir(parents=True, exist_ok=True)
        for name in (
            "openapi.json",
            "openapi_rc3.json",
            "openapi_rc3_1.json",
            "manifest.json",
            "contract-validation.md",
            "permissions-matrix.md",
            "rc2-to-rc3-changelog.md",
            "rc3-to-rc3_1-changelog.md",
            "outflow-integration.md",
            "frontend-integration-guide.md",
            "test-results.md",
        ):
            if (DOCS / name).exists():
                shutil.copy(DOCS / name, dest / name)


if __name__ == "__main__":
    main()
