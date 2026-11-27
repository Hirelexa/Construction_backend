"""Keeps the code graph (graphify-out/graph.json) in step with the code. Standard library only.

    python scripts/graph_tool.py update    commit hook: refresh the graph and add it to the commit
    python scripts/graph_tool.py setup     once per clone: register the git merge rule for the graph
    python scripts/graph_tool.py check     CI: is the committed graph what a fresh build gives?
    python scripts/graph_tool.py version   the Graphify version this repo is pinned to

Graphify reads the code on this machine only (no AI model, no network, no API key). The graph is a
map of files, functions, classes and how they call each other, so an assistant can ask "what calls
this?" instead of searching many files. See the README, section "Code graph".
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# The one place the version is pinned. The README install line and the CI job both read it from here.
PINNED_VERSION = "0.9.121"
GRAPH = "graphify-out/graph.json"
# Fields that change with the build, not with the code: the cluster labels and the commit it ran on.
NODE_NOISE = ("community", "community_name")


def _env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONHASHSEED": "0",  # keeps the clustering stable from one run to the next
        "GRAPHIFY_BACKEND": "none",  # code only: no AI model is ever called
        "GRAPHIFY_NO_TIPS": "1",
        "GRAPHIFY_QUERY_LOG_DISABLE": "1",
    }


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], capture_output=True, check=check)  # noqa: S603, S607


def _installed_version(exe: str) -> str | None:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60)  # noqa: S603
    except (OSError, subprocess.TimeoutExpired):
        return None
    words = out.stdout.split()
    return words[-1] if words else None


def structure(graph_bytes: bytes) -> tuple[dict[str, str], list[str]]:
    """The code's shape: nodes by id and every edge, without the fields that follow the build."""
    data = json.loads(graph_bytes)
    nodes = {
        n["id"]: json.dumps({k: v for k, v in n.items() if k not in NODE_NOISE}, sort_keys=True)
        for n in data.get("nodes", [])
    }
    edges = sorted(json.dumps(e, sort_keys=True) for e in data.get("links", []))
    return nodes, edges


def same_structure(a: bytes, b: bytes) -> bool:
    return structure(a) == structure(b)


def update() -> int:
    """Commit hook. Never blocks a commit: if anything is missing it says so and lets it through."""
    if os.environ.get("GRAPHIFY_SKIP_HOOK") == "1":
        return 0
    if not Path(GRAPH).exists():
        return 0  # this clone has no graph yet
    staged = _git("diff", "--cached", "--name-only").stdout.decode().split()
    if not any(not p.startswith("graphify-out/") for p in staged):
        return 0  # nothing but the graph itself is staged
    exe = shutil.which("graphify")
    if exe is None:
        print(
            "graphify: not installed, so the code graph was NOT updated for this commit.\n"
            f'  Install once: uv tool install "graphifyy=={PINNED_VERSION}" (see README, Code graph).'
        )
        return 0
    version = _installed_version(exe)
    if version != PINNED_VERSION:
        print(
            f"graphify: you have {version}, this repo uses {PINNED_VERSION}. Graph left as it was."
        )
        print(f'  Fix: uv tool install --reinstall "graphifyy=={PINNED_VERSION}"')
        return 0
    committed = _git("show", f"HEAD:{GRAPH}", check=False)
    print("graphify: updating the code graph ...")
    result = subprocess.run([exe, "update", "."], env=_env(), capture_output=True, text=True)  # noqa: S603
    if result.returncode != 0:
        print("graphify: the update failed, so the graph was NOT updated for this commit:")
        print("  " + (result.stdout + result.stderr).strip().splitlines()[-1][:200])
        return 0
    if committed.returncode == 0 and same_structure(committed.stdout, Path(GRAPH).read_bytes()):
        # The code's shape did not change (a comment, a doc, a test body): keep the committed file
        # as it is, so history does not grow and nobody gets a pointless merge.
        Path(GRAPH).write_bytes(committed.stdout)
        print("graphify: the graph is unchanged by this commit.")
        return 0
    _git("add", "-f", GRAPH)
    print("graphify: graph updated and added to this commit.")
    return 0


def setup() -> int:
    """Once per clone: tell git how to merge two people's updates of the graph."""
    for key, value in (
        ("merge.graphify.name", "graphify graph.json union merge"),
        ("merge.graphify.driver", "graphify merge-driver %O %A %B"),
    ):
        _git("config", "--local", key, value)
    print("merge rule for graphify-out/graph.json: registered in this clone.")
    exe = shutil.which("graphify")
    if exe is None:
        print(
            f'graphify is not installed. Install it once: uv tool install "graphifyy=={PINNED_VERSION}"'
        )
        print("then open a new terminal (or run: uv tool update-shell).")
        return 1
    version = _installed_version(exe)
    print(f"graphify {version} found at {exe}")
    if version != PINNED_VERSION:
        print(
            f'this repo uses {PINNED_VERSION}: uv tool install --reinstall "graphifyy=={PINNED_VERSION}"'
        )
        return 1
    return 0


def check() -> int:
    """CI: build the graph from scratch and compare its shape with the committed one."""
    exe = shutil.which("graphify")
    if exe is None or not Path(GRAPH).exists():
        print("graphify or the committed graph is missing.")
        return 1
    committed = Path(GRAPH).read_bytes()
    result = subprocess.run(  # noqa: S603  fixed argument lists, never user input
        [exe, "extract", ".", "--code-only"], env=_env(), capture_output=True, text=True
    )
    if result.returncode != 0:
        print(result.stdout[-800:] + result.stderr[-800:])
        return 1
    fresh = Path(GRAPH).read_bytes()
    Path(GRAPH).write_bytes(committed)  # leave the working tree as it was
    old_nodes, old_edges = structure(committed)
    new_nodes, new_edges = structure(fresh)
    if (old_nodes, old_edges) == (new_nodes, new_edges):
        print(f"The committed graph is current ({len(new_nodes)} nodes, {len(new_edges)} edges).")
        return 0
    missing = sorted(set(new_nodes) - set(old_nodes))
    gone = sorted(set(old_nodes) - set(new_nodes))
    message = (
        "graphify-out/graph.json is behind the code: "
        f"{len(missing)} nodes would be added, {len(gone)} removed, "
        f"{abs(len(new_edges) - len(old_edges))} edges differ. "
        "Fix: install the hook (README, Code graph) or run `graphify update .` and commit the file."
    )
    print(message)
    print("  e.g. added:", missing[:3], "removed:", gone[:3])
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning title=Code graph is behind::{message}")
    return 1


def main(argv: list[str]) -> int:
    commands = {"update": update, "setup": setup, "check": check}
    if len(argv) == 2 and argv[1] == "version":
        print(PINNED_VERSION)
        return 0
    if len(argv) != 2 or argv[1] not in commands:
        print(__doc__)
        return 2
    return commands[argv[1]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
