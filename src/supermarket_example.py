"""Minimal Super Market API example: check account, list markets, read a price.

No third-party dependencies. Reads the API key from .env next to this file.
Run: python src/supermarket_example.py
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


# .env lives in the project root (one level above src/).
ENV_PATH = Path(__file__).resolve().parents[1] / ".env"


def load_env(path=ENV_PATH):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env()
API_KEY = os.environ["SUPERMARKET_API_KEY"]
BASE_URL = os.environ.get("SUPERMARKET_BASE_URL", "https://www.thesuper.market/api/v1")


def api(method, path, params=None, body=None):
    """Call the API and return parsed JSON. Raises RuntimeError with the error code on failure."""
    url = BASE_URL + path
    if params:
        query = {k: v for k, v in params.items() if v is not None}
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {API_KEY}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read()).get("error", {})
        except ValueError:
            err = {}
        raise RuntimeError(f"{e.code} {err.get('code')}: {err.get('message')}") from None


def place_limit_order(exchange_id, side, action, quantity, price, tournament_id=None):
    """Place a limit order (needs `trade` scope). Price is YES-denominated, 0.005 tick."""
    return api("POST", "/orders", body={
        "idempotencyKey": str(uuid.uuid4()),
        "exchangeId": exchange_id,
        "side": side,          # "yes" | "no"
        "action": action,      # "buy" | "sell"
        "quantity": quantity,
        "price": price,
        "tournamentId": tournament_id,
    })


if __name__ == "__main__":
    account = api("GET", "/account")
    print("Account:", json.dumps(account, indent=2))

    markets = api("GET", "/markets", params={"limit": 5, "status": "open"})
    for m in markets["data"]:
        print(f"[{m['id']}] {m['title']}")

    if markets["data"]:
        first = markets["data"][0]
        exchange_id = first["exchanges"][0]["id"]
        contexts = first.get("contexts") or []
        tournament = contexts[0].get("tournament") if contexts else None
        tournament_id = tournament["id"] if tournament else None

        price = api("GET", f"/exchanges/{exchange_id}/price", params={"tournamentId": tournament_id})
        print(f"Price for exchange {exchange_id}:", json.dumps(price, indent=2))

        # Uncomment to place a real order:
        # print(place_limit_order(exchange_id, "yes", "buy", 10, 0.42, tournament_id))
