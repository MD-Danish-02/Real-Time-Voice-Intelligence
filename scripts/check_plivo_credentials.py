"""Check Plivo Auth ID/token validity without printing credential contents.

Run from the repository root with the project Python environment. This sends
one read-only GET request to Plivo's account endpoint.
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import quote

import httpx


API_ROOT = Path(__file__).resolve().parents[1] / "apps" / "api"
sys.path.insert(0, str(API_ROOT))

try:
    from app.core.config import settings  # noqa: E402
except Exception:
    print("http_status=not_attempted token_length=0")
    raise SystemExit(2)


def main() -> int:
    auth_id = settings.PLIVO_AUTH_ID
    auth_token = settings.PLIVO_AUTH_TOKEN
    token_length = len(auth_token) if auth_token else 0

    if not auth_id or not auth_token:
        print(f"http_status=not_attempted token_length={token_length}")
        return 2

    account_path = quote(auth_id, safe="")
    url = f"https://api.plivo.com/v1/Account/{account_path}/"
    try:
        response = httpx.get(
            url,
            auth=httpx.BasicAuth(auth_id, auth_token),
            timeout=15.0,
        )
    except Exception:
        print(f"http_status=unavailable token_length={token_length}")
        return 1

    print(f"http_status={response.status_code} token_length={token_length}")
    return 0 if response.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
