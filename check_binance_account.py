import hashlib
import hmac
import os
import pathlib
import time
from urllib.parse import urlencode

import requests


ROOT = pathlib.Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
BASE_URL = "https://fapi.binance.com"


def load_env() -> dict:
    env = {}
    if not ENV_FILE.exists():
        raise FileNotFoundError(f".env file not found at {ENV_FILE}")

    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip()
    return env


def signed_request(api_key: str, api_secret: str, endpoint: str, params: dict | None = None) -> dict:
    params = dict(params or {})
    params["timestamp"] = str(int(time.time() * 1000))
    params["recvWindow"] = "60000"

    query_string = urlencode(params)
    signature = hmac.new(api_secret.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256).hexdigest()

    response = requests.get(
        f"{BASE_URL}{endpoint}",
        headers={"X-MBX-APIKEY": api_key},
        params={**params, "signature": signature},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def main() -> None:
    env = load_env()

    api_key = env.get("BINANCE_API_KEY", "") or os.getenv("BINANCE_API_KEY", "")
    api_secret = env.get("BINANCE_API_SECRET", "") or os.getenv("BINANCE_API_SECRET", "")

    if not api_key or not api_secret:
        raise RuntimeError("BINANCE_API_KEY and BINANCE_API_SECRET must be set in .env")

    print("=== Binance Futures Account Summary ===")
    try:
        data = signed_request(api_key, api_secret, "/fapi/v3/account")
    except requests.HTTPError as exc:
        print(f"HTTP error: {exc}")
        return
    except Exception as exc:
        print(f"Request failed: {exc}")
        return

    if "code" in data and "msg" in data:
        print(f"Binance error: {data['code']} - {data['msg']}")
        return

    print(f"Can Trade: {data.get('canTrade', 'N/A')}")
    print(f"Total Wallet Balance: {data.get('totalWalletBalance', 'N/A')}")
    print(f"Total Unrealized Profit: {data.get('totalUnrealizedProfit', 'N/A')}")
    print(f"Available Balance: {data.get('availableBalance', 'N/A')}")
    print(f"Total Margin Balance: {data.get('totalMarginBalance', 'N/A')}")

    positions = data.get("positions", []) or []
    open_positions = [
        position
        for position in positions
        if str(position.get("positionAmt", "0")) not in {"0", "0.00", "0.00000000", "0.000000"}
    ]

    if open_positions:
        print("\nOpen Positions:")
        for position in open_positions:
            print(
                f"- {position.get('symbol', 'N/A')}: "
                f"side={position.get('positionSide', 'N/A')}, "
                f"qty={position.get('positionAmt', 'N/A')}, "
                f"unrealizedPnl={position.get('unrealizedProfit', 'N/A')}"
            )
    else:
        print("\nOpen Positions: none")


if __name__ == "__main__":
    main()
