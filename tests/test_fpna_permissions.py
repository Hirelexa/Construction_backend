"""Every permission key the RC4 and RC4.1 routes demand is registered, and no viewer default writes."""

from app.main import create_app
from app.modules.auth.permissions import DEFAULT_ROLES, MODULE_PERMISSIONS


def _keys() -> set[str]:
    keys: set[str] = set()
    for item in create_app().openapi()["paths"].values():
        for op in item.values():
            if isinstance(op, dict) and str(op.get("operationId", "")).startswith("rc4"):
                keys.add(op["x-permission"])
    return keys - {""}


def test_every_route_permission_is_registered() -> None:
    keys = _keys()
    assert len(keys) >= 15
    assert keys <= set(MODULE_PERMISSIONS)


def test_fifteen_planning_groups_plus_setup() -> None:
    groups = {k.split(":")[0] for k in MODULE_PERMISSIONS if k.startswith("fpna_")}
    assert len(groups) == 16
    assert "fpna_setup" in groups


def test_viewer_defaults_hold_no_fpna_write_or_act_key() -> None:
    viewer = next(r for r in DEFAULT_ROLES if r.name == "Viewer")
    writes = {k for k in viewer.permissions if k.startswith("fpna_") and not k.endswith(":view")}
    assert writes == set()
