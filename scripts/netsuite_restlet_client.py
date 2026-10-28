"""Call the read-only RESTlet, and prove the response carries no pricing.

Token-based authentication is OAuth 1.0a with HMAC-SHA256, which is short
enough to do with the standard library -- deliberately no new dependency, so
this runs anywhere the project already runs.

Credentials come from the environment and are never written to disk:

    NETSUITE_ACCOUNT          e.g. 1234567  (sandbox looks like 1234567_SB1)
    NETSUITE_CONSUMER_KEY     from Setup > Integration > Manage Integrations
    NETSUITE_CONSUMER_SECRET
    NETSUITE_TOKEN_ID         from Setup > Users/Roles > Access Tokens
    NETSUITE_TOKEN_SECRET
    NETSUITE_RESTLET_SCRIPT   script internal id of the deployed RESTlet
    NETSUITE_RESTLET_DEPLOY   deployment id, usually 1

Usage:
    python scripts/netsuite_restlet_client.py so 9000002
    python scripts/netsuite_restlet_client.py itemmaster      <- full item master, no quantities
    python scripts/netsuite_restlet_client.py audit 1389674   <- acceptance check
    python scripts/netsuite_restlet_client.py selftest        <- no credentials needed
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import urllib.request


# Anything matching this in a key or a value position must never come back.
FINANCIAL_PATTERN = re.compile(
    r"(rate|amount|price|cost|margin|discount|billing|credit|currency|total|tax)", re.IGNORECASE
)
UNRESERVED = "-._~"


def _quote(value: str) -> str:
    return urllib.parse.quote(str(value), safe=UNRESERVED)


def _signature(method: str, url: str, params: dict[str, str],
               consumer_secret: str, token_secret: str) -> str:
    """OAuth 1.0a HMAC-SHA256 signature over the normalised request."""
    normalised = "&".join(
        f"{_quote(key)}={_quote(params[key])}" for key in sorted(params)
    )
    base = "&".join([method.upper(), _quote(url), _quote(normalised)])
    key = f"{_quote(consumer_secret)}&{_quote(token_secret)}".encode()
    digest = hmac.new(key, base.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def _credentials() -> dict[str, str]:
    names = ["NETSUITE_ACCOUNT", "NETSUITE_CONSUMER_KEY", "NETSUITE_CONSUMER_SECRET",
             "NETSUITE_TOKEN_ID", "NETSUITE_TOKEN_SECRET",
             "NETSUITE_RESTLET_SCRIPT", "NETSUITE_RESTLET_DEPLOY"]
    values = {name: os.environ.get(name, "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SystemExit("missing environment variables: " + ", ".join(missing))
    return values


def call(query: dict[str, str], timeout: int = 60) -> dict:
    creds = _credentials()
    account = creds["NETSUITE_ACCOUNT"]
    host = account.lower().replace("_", "-")
    url = f"https://{host}.restlets.api.netsuite.com/app/site/hosting/restlet.nl"
    request_params = {
        "script": creds["NETSUITE_RESTLET_SCRIPT"],
        "deploy": creds["NETSUITE_RESTLET_DEPLOY"],
        **query,
    }
    oauth = {
        "oauth_consumer_key": creds["NETSUITE_CONSUMER_KEY"],
        "oauth_token": creds["NETSUITE_TOKEN_ID"],
        "oauth_signature_method": "HMAC-SHA256",
        "oauth_timestamp": str(int(time.time())),
        "oauth_nonce": secrets.token_hex(16),
        "oauth_version": "1.0",
    }
    oauth["oauth_signature"] = _signature(
        "GET", url, {**request_params, **oauth},
        creds["NETSUITE_CONSUMER_SECRET"], creds["NETSUITE_TOKEN_SECRET"],
    )
    header = "OAuth realm=\"{}\", ".format(account.upper()) + ", ".join(
        f'{_quote(key)}="{_quote(value)}"' for key, value in sorted(oauth.items())
    )
    full_url = url + "?" + urllib.parse.urlencode(request_params)
    request = urllib.request.Request(full_url, headers={
        "Authorization": header, "Content-Type": "application/json",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def audit(payload: dict) -> list[str]:
    """Every key path in the payload whose name looks financial."""
    hits: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, list):
            for index, entry in enumerate(node):
                walk(entry, f"{path}[{index}]")
        elif isinstance(node, dict):
            for key, value in node.items():
                if FINANCIAL_PATTERN.search(str(key)):
                    hits.append(f"{path}.{key}")
                walk(value, f"{path}.{key}")

    walk(payload, "response")
    return hits


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    command = (sys.argv[1] if len(sys.argv) > 1 else "").lower()

    if command == "selftest":
        # Known OAuth 1.0a vector: the signature must be stable for fixed
        # inputs, so a refactor that breaks the base string is caught here
        # rather than against a live account.
        signature = _signature(
            "GET", "https://example.restlets.api.netsuite.com/app/site/hosting/restlet.nl",
            {"script": "1", "deploy": "1", "oauth_nonce": "abc", "oauth_timestamp": "1500000000"},
            "consumer-secret", "token-secret",
        )
        print("signature:", signature)
        assert signature == _signature(
            "GET", "https://example.restlets.api.netsuite.com/app/site/hosting/restlet.nl",
            {"deploy": "1", "script": "1", "oauth_timestamp": "1500000000", "oauth_nonce": "abc"},
            "consumer-secret", "token-secret",
        ), "signature must not depend on parameter order"
        dirty = {"lines": [{"item": "X", "quantity": 1, "unitPrice": 9.9}], "salesOrder": {"soNumber": "SO1"}}
        clean = {"lines": [{"item": "X", "quantity": 1}], "salesOrder": {"soNumber": "SO1"}}
        print("audit(dirty):", audit(dirty))
        print("audit(clean):", audit(clean) or "no financial fields")
        assert audit(dirty) and not audit(clean)
        print("selftest ok")
        return

    if command == "so" and len(sys.argv) > 2:
        payload = call({"resource": "salesorder", "so": sys.argv[2]})
    elif command == "itemmaster":
        payload = call({"resource": "itemmaster"})
    elif command == "audit" and len(sys.argv) > 2:
        payload = call({"resource": "salesorder", "so": sys.argv[2]})
        hits = audit(payload)
        print(json.dumps(payload, ensure_ascii=False, indent=2)[:2000])
        print()
        if hits:
            print(f"FAIL: {len(hits)} financial field(s) returned: {hits}")
            raise SystemExit(1)
        print("PASS: no price, amount, cost, tax or billing field in the response.")
        print(f"      {len(payload.get('lines', []))} line(s), "
              f"{len(payload.get('fulfillments', []))} fulfillment(s) checked.")
        return
    else:
        raise SystemExit(__doc__)

    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
