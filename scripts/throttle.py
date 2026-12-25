"""Login throttling is respected, never reset: wait for what the server asks (``Retry-After``)."""

import httpx

MAX_WAIT = 90.0


def retry_after(response: httpx.Response) -> float:
    try:
        wait = float(response.headers.get("Retry-After", "15"))
    except ValueError:
        wait = 15.0
    return min(max(wait, 1.0) + 1.0, MAX_WAIT)
