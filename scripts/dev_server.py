"""Run the API for local development.

    uv run python scripts/dev_server.py            # http://127.0.0.1:8000
    uv run python scripts/dev_server.py --reload   # restart when a file changes

Why not plain ``uvicorn``: on Windows, Python's default event loop (Proactor) closes the listening socket
for good the first time a client drops a connection while it is being accepted (``WinError 64: The specified
network name is no longer available``). The process stays up, but nothing can reach it any more, so the
frontend says it cannot reach the server. The selector loop does not do that, so this starts uvicorn on it.
Nothing here changes how the app behaves; deployments (Linux) already use the selector loop.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn

# Run from anywhere: `app` lives next to this folder, not inside it.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the API for local development.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="restart when a file changes")
    args = parser.parse_args()
    uvicorn.run(
        "app.main:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        reload=args.reload,
        app_dir=str(ROOT),
        loop="asyncio:SelectorEventLoop",
    )


if __name__ == "__main__":
    main()
