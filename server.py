import hashlib
import hmac
import json
import logging
import mimetypes
import os
import time
import urllib.parse
import urllib.request
from decimal import Decimal
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aetherforge.dns_fix import patch_dns
patch_dns()

from aetherforge.config import TradingMode, load_config, validate_live_environment
from aetherforge.runtime import TradingRuntime
from aetherforge.reconciliation_loop import ReconciliationLoop
from aetherforge.reconciliation import ReconciliationEngine
from aetherforge.safety import evaluate_safety
from aetherforge.market_data_service import MarketDataService
from aetherforge.position_manager import PositionManager
from aetherforge.execution import OrderManager
from aetherforge.risk import RiskEngine
from aetherforge.ai import AIEngine
from aetherforge.pnl_tracker import PnlTracker
from aetherforge.postgres_store import PostgresStateStore
from aetherforge.lease import LeaseManager, TradingGate, build_instance_id
from aetherforge.startup import StartupCoordinator
from aetherforge.live_strategy import LiveStrategyService
from aetherforge.exchange_precision import configure_symbol

ENV_FILE = ROOT / ".env"
BASE_URL = "https://fapi.binance.com"
trading_gate = TradingGate()
lease_manager = None
strategy_service = None
startup_result = None


def env_value(env: dict, name: str) -> str:
    """Read an env value, accepting the optional quotes commonly used in .env files."""
    value = os.getenv(name, "") or env.get(name, "")
    return value.strip().strip('"').strip("'")


def live_trading_enabled() -> bool:
    settings = load_env()
    return bool(
        trading_gate.snapshot()["enabled"]
        and trading_runtime is not None
        and trading_runtime.snapshot()["trading_enabled"]
    ) and (
        env_value(settings, "TRADING_MODE").upper() == "LIVE"
        and env_value(settings, "ENABLE_LIVE_TRADING").lower() == "true"
        and env_value(settings, "LIVE_CONFIRMATION").lower() == "true"
    )


def bot_trading_enabled() -> bool:
    return live_trading_enabled()


def set_env_flag(name: str, enabled: bool) -> None:
    """Update one local feature flag while preserving the secret values in .env."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    replacement = f"{name}={'true' if enabled else 'false'}"
    replaced = False
    output = []
    for line in lines:
        if "=" in line and not line.lstrip().startswith("#") and line.split("=", 1)[0].strip() == name:
            output.append(replacement)
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append(replacement)
    ENV_FILE.write_text("\n".join(output) + "\n", encoding="utf-8")



def trading_controls() -> dict:
    return {
        "mode": env_value(load_env(), "TRADING_MODE").upper() or "PAPER",
        "live_trading_enabled": live_trading_enabled(),
        "active_automated_strategies": ["HTF_SWEEP_CISD_SAFE"],
        "supported_symbols": ["XRPUSDT"],
        "trading_gate": trading_gate.snapshot(),
    }


def load_env() -> dict:
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def read_recent_bot_events(limit: int = 8) -> list[dict]:
    if "trading_runtime" not in globals() or trading_runtime is None:
        return []
    events = trading_runtime.store.recent_events(limit)
    return [
        {
            "event_type": event["event_type"],
            "message": event["payload"].get("message") or event["payload"].get("reason") or event["event_type"],
            "timestamp": event["created_at"],
            "symbol": event.get("symbol"),
        }
        for event in reversed(events)
    ]


def build_live_performance_payload(bot_snapshot: dict) -> dict:
    backtest_metrics = {}
    events = read_recent_bot_events(8)
    trade_count = sum(1 for e in events if e.get("event_type") == "trade")
    signal_count = sum(1 for e in events if e.get("event_type") == "signal")
    last_event = events[-1] if events else {}
    summary = (
        f"Live strategy is {bot_snapshot.get('status', 'Stopped')} with "
        f"{trade_count} trade event(s) and {signal_count} signal event(s)."
    )
    return {
        "backtest": backtest_metrics,
        "live": {
            "status": bot_snapshot.get("status", "Stopped"),
            "running": bot_snapshot.get("running", False),
            "last_action": bot_snapshot.get("last_action", "No action taken"),
            "trade_count": trade_count,
            "signal_count": signal_count,
            "last_event": last_event.get("message", "No events yet"),
        },
        "summary": summary,
    }


def get_binance_user_trades(symbol: str = "XRPUSDT", limit: int = 500) -> list[dict]:
    res = binance_signed_request("GET", "/fapi/v1/userTrades", {"symbol": symbol, "limit": str(limit)})
    if isinstance(res, list):
        return res
    return []


def _trade_time_str(ts_ms: int) -> str:
    try:
        return datetime.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "—"


def _pair_round_trip_trades(trades: list[dict]) -> tuple[list[dict], dict[str, list[dict]]]:
    roundtrips: list[dict] = []
    open_lots: dict[str, list[dict]] = {}
    sorted_trades = sorted([t for t in trades if t.get("qty")], key=lambda t: int(t.get("time", 0)))
    for trade in sorted_trades:
        position_side = trade.get("positionSide") or "BOTH"
        pool = open_lots.setdefault(position_side, [])
        qty = Decimal(str(trade.get("qty", "0")))
        if qty == 0:
            continue
        is_buy = str(trade.get("isBuyer", "false")).lower() in {"true", "1", "yes"}
        sign = qty if is_buy else -qty
        price = Decimal(str(trade.get("price", "0")))
        time_ms = int(trade.get("time", 0))
        side = "BUY" if is_buy else "SELL"

        if pool and pool[0]["qty"] * sign < 0:
            remaining = sign
            while remaining != 0 and pool and pool[0]["qty"] * remaining < 0:
                lot = pool[0]
                close_qty = min(abs(remaining), abs(lot["qty"]))
                closed_qty = close_qty
                entry_price = lot["price"]
                close_price = price
                direction = "LONG" if lot["qty"] > 0 else "SHORT"
                pnl = ((close_price - entry_price) if direction == "LONG" else (entry_price - close_price)) * closed_qty
                roundtrips.append({
                    "position_side": position_side,
                    "direction": direction,
                    "quantity": float(closed_qty),
                    "entry_price": float(entry_price),
                    "close_price": float(close_price),
                    "result_usdt": float(pnl),
                    "entry_time": lot["time"],
                    "close_time": time_ms,
                    "entry_time_str": _trade_time_str(lot["time"]),
                    "close_time_str": _trade_time_str(time_ms),
                })
                if abs(close_qty) == abs(lot["qty"]):
                    pool.pop(0)
                else:
                    if lot["qty"] > 0:
                        lot["qty"] -= close_qty
                    else:
                        lot["qty"] += close_qty
                if remaining < 0:
                    remaining += close_qty
                else:
                    remaining -= close_qty
            if remaining != 0:
                pool.append({"qty": remaining, "price": price, "time": time_ms, "side": side})
        else:
            pool.append({"qty": sign, "price": price, "time": time_ms, "side": side})
    return roundtrips, open_lots


def _is_nonzero_position_amt(value: str | int | float | Decimal | None) -> bool:
    try:
        return Decimal(str(value or "0")) != Decimal("0")
    except Exception:
        return False


def get_real_position_risk() -> list[dict]:
    res = binance_signed_request("GET", "/fapi/v2/positionRisk")
    if isinstance(res, list):
        out = []
        for position in res:
            if _is_nonzero_position_amt(position.get("positionAmt")):
                position["unrealizedProfit"] = position.get("unrealizedProfit") or position.get("unRealizedProfit") or "0.00"
                out.append(position)
        return out
    return []


def build_trade_history_payload(account_info: dict, trades: list[dict] | None = None) -> dict:
    if trades is None:
        trades = get_binance_user_trades("XRPUSDT", limit=500)
    roundtrips, _ = _pair_round_trip_trades(trades)
    today = datetime.now().date()
    yesterday = today - timedelta(days=1)

    def _date_for(ts_ms: int) -> datetime.date:
        try:
            return datetime.fromtimestamp(ts_ms / 1000).date()
        except Exception:
            return today

    today_closed = [r for r in roundtrips if _date_for(r["close_time"]) == today]
    yesterday_closed = [r for r in roundtrips if _date_for(r["close_time"]) == yesterday]
    open_positions = []
    for position in account_info.get("positions", []):
        if str(position.get("positionAmt", "0")) in {"0", "0.00", "0.00000000", "0.000000"}:
            continue
        open_positions.append({
            "symbol": position.get("symbol", "XRPUSDT"),
            "side": "LONG" if float(position.get("positionAmt", "0")) > 0 else "SHORT",
            "quantity": float(abs(Decimal(str(position.get("positionAmt", "0"))))),
            "entry_price": float(Decimal(str(position.get("entryPrice", "0")))) if position.get("entryPrice") else 0.0,
            "mark_price": float(Decimal(str(position.get("markPrice", "0")))) if position.get("markPrice") else 0.0,
            "unrealized_pnl": float(Decimal(str(position.get("unrealizedProfit", "0")))) if position.get("unrealizedProfit") else 0.0,
            "position_side": position.get("positionSide", "BOTH"),
        })
    total_unrealized = sum(p["unrealized_pnl"] for p in open_positions)
    penalty = max(0.0, -total_unrealized)
    return {
        "open_trade_penalty": penalty,
        "open_positions": open_positions,
        "today_open_count": len(open_positions),
        "today_closed_trades": today_closed,
        "yesterday_closed_trades": yesterday_closed,
        "today_closed_result_usdt": sum(r["result_usdt"] for r in today_closed),
        "yesterday_closed_result_usdt": sum(r["result_usdt"] for r in yesterday_closed),
        "recent_closed_trades": roundtrips[-5:],
    }


def binance_signed_request(method: str, endpoint: str, params: dict | None = None) -> dict:
    env = load_env()
    api_key = env_value(env, "BINANCE_API_KEY")
    api_secret = env_value(env, "BINANCE_API_SECRET")

    if not api_key or not api_secret:
        return {"error": True, "message": "BINANCE_API_KEY and BINANCE_API_SECRET not set in .env"}

    params = dict(params or {})
    params["timestamp"] = str(int(time.time() * 1000))
    params["recvWindow"] = "60000"

    query_string = urllib.parse.urlencode(params)
    signature = hmac.new(api_secret.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256).hexdigest()
    full_url = f"{BASE_URL}{endpoint}?{query_string}&signature={signature}"

    headers = {"X-MBX-APIKEY": api_key, "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    try:
        req = urllib.request.Request(full_url, headers=headers, method=method.upper())
        with urllib.request.urlopen(req, timeout=6) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8")
        try:
            return json.loads(error_body)
        except Exception:
            return {"error": True, "code": e.code, "message": str(e)}
    except Exception as exc:
        return {"error": True, "message": str(exc)}


def get_real_account_info() -> dict:
    res = binance_signed_request("GET", "/fapi/v3/account")
    if "error" in res or ("code" in res and res.get("code") != 200):
        return {
            "ok": False,
            "can_trade": False,
            "total_wallet_balance": "0.00",
            "available_balance": "0.00",
            "unrealized_pnl": "0.00",
            "margin_balance": "0.00",
            "positions": [],
            "error_detail": res,
        }

    positions = res.get("positions")
    if not isinstance(positions, list):
        positions = get_real_position_risk()
    open_positions = [
        p for p in positions
        if _is_nonzero_position_amt(p.get("positionAmt"))
    ]

    enriched_positions = []
    for p in open_positions:
        try:
            amt = float(p.get("positionAmt", 0))
            entry = float(p.get("entryPrice", 0) or 0)
            mark = float(p.get("markPrice", 0) or 0)
            pnl = float(p.get("unrealizedProfit") or p.get("unRealizedProfit") or 0)
            lev = int(p.get("leverage", 20) or 20)
            pos_side = p.get("positionSide") or ("LONG" if amt > 0 else "SHORT")
            notional = abs(amt) * mark if mark > 0 else abs(amt) * entry
            margin = notional / lev if lev > 0 else 0
            roe = (pnl / margin * 100) if margin > 0 else 0.0
            enriched_positions.append({
                "symbol": p.get("symbol"),
                "positionSide": pos_side,
                "positionAmt": str(amt),
                "quantity": abs(amt),
                "entryPrice": str(entry),
                "markPrice": str(mark),
                "unrealizedProfit": str(pnl),
                "unrealized_pnl": round(pnl, 4),
                "pnl_percentage": round(roe, 2),
                "leverage": lev,
                "margin": round(margin, 4),
                "notional": round(notional, 2),
            })
        except Exception:
            enriched_positions.append(p)

    return {
        "ok": True,
        "can_trade": True if res.get("canTrade") is not False else False,
        "total_wallet_balance": str(res.get("totalWalletBalance", "0.00")),
        "available_balance": str(res.get("availableBalance", "0.00")),
        "unrealized_pnl": str(res.get("totalUnrealizedProfit", "0.00")),
        "margin_balance": str(res.get("totalMarginBalance", "0.00")),
        "positions": enriched_positions,
    }


market_data_service = MarketDataService(stale_seconds=int(os.getenv("DATA_STALE_SECONDS", "120")))
ai_engine = AIEngine()

trading_runtime = None
pnl_tracker = None
position_manager = None
order_manager = None
reconciliation_loop = None


def _binance_exchange_client():
    class _Client:
        def position(self, symbol):
            r = binance_signed_request("GET", "/fapi/v3/positionRisk", {"symbol": symbol})
            if isinstance(r, list): return r
            if isinstance(r, dict) and "positionAmt" in r: return r
            return r if isinstance(r, dict) else {"error": True, "message": "invalid position response"}
        def open_orders(self, symbol):
            r = binance_signed_request("GET", "/fapi/v1/openOrders", {"symbol": symbol})
            return r if isinstance(r, list) else (r if isinstance(r, dict) else {"error": True, "message": "invalid open-orders response"})
        def create_order(self, **kw): return binance_signed_request("POST", "/fapi/v1/order", kw)
        def query_order(self, **kw): return binance_signed_request("GET", "/fapi/v1/order", kw)
        def cancel_order(self, **kw): return binance_signed_request("DELETE", "/fapi/v1/order", kw)
    return _Client()

def _fetch_completed_candles():
    url = f"{BASE_URL}/fapi/v1/klines?symbol=XRPUSDT&interval=15m&limit=1000"
    request = urllib.request.Request(url, headers={"User-Agent": "AetherForge/1.0"})
    with urllib.request.urlopen(request, timeout=10) as response:
        rows = json.loads(response.read().decode("utf-8"))
    from aetherforge.market_data import Candle, validate_candles

    now_ms = int(time.time() * 1000)
    candles = [
        Candle(
            timestamp=int(row[0]), open=float(row[1]), high=float(row[2]),
            low=float(row[3]), close=float(row[4]), volume=float(row[5]),
            closed=int(row[6]) < now_ms,
        )
        for row in rows
        if int(row[6]) < now_ms
    ]
    completed = validate_candles(candles)
    market_data_service.record("XRPUSDT", "15m", completed)
    return completed


def _account_data() -> dict:
    data = get_real_account_info()
    if not data.get("ok"):
        raise RuntimeError(f"broker account request failed: {data.get('error_detail')!r}")
    return data


def _fetch_position(symbol: str) -> dict:
    response = binance_signed_request("GET", "/fapi/v3/positionRisk", {"symbol": symbol})
    if isinstance(response, dict) and response.get("error"):
        return response
    if isinstance(response, list):
        nonzero = [position for position in response if _is_nonzero_position_amt(position.get("positionAmt"))]
        if len(nonzero) > 1:
            raise RuntimeError(f"multiple hedge-mode positions found for {symbol}; manual reconciliation required")
        return nonzero[0] if nonzero else {"symbol": symbol, "positionAmt": "0"}
    return response if isinstance(response, dict) else {"error": True, "message": "invalid position response"}


def _fetch_user_trades(symbol: str, start_time: int) -> list[dict]:
    response = binance_signed_request(
        "GET", "/fapi/v1/userTrades",
        {"symbol": symbol, "startTime": str(start_time), "limit": "1000"},
    )
    if isinstance(response, list):
        return response
    raise RuntimeError(f"broker user-trades request failed: {response!r}")


def _configure_exchange_filters() -> None:
    request = urllib.request.Request(
        f"{BASE_URL}/fapi/v1/exchangeInfo",
        headers={"User-Agent": "AetherForge/1.0"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        exchange_info = json.loads(response.read().decode("utf-8"))
    symbol_info = next(
        (item for item in exchange_info.get("symbols", []) if item.get("symbol") == "XRPUSDT"),
        None,
    )
    if symbol_info is None or symbol_info.get("status") != "TRADING":
        raise RuntimeError("XRPUSDT is not currently tradable on the futures exchange")
    filters = {item["filterType"]: item for item in symbol_info.get("filters", [])}
    lot = filters.get("LOT_SIZE")
    market_lot = filters.get("MARKET_LOT_SIZE", lot)
    price_filter = filters.get("PRICE_FILTER")
    notional_filter = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL")
    if not lot or not market_lot or not price_filter or not notional_filter:
        raise RuntimeError("exchange metadata is missing required XRPUSDT precision filters")
    from decimal import Decimal

    configure_symbol(
        "XRPUSDT",
        step=str(max(Decimal(lot["stepSize"]), Decimal(market_lot["stepSize"]))),
        tick=price_filter["tickSize"],
        min_qty=str(max(Decimal(lot["minQty"]), Decimal(market_lot["minQty"]))),
        min_notional=str(
            notional_filter.get("notional")
            or notional_filter.get("minNotional")
            or ""
        ),
    )


def initialize_trading_app() -> None:
    """Run all mandatory preflight steps before allowing the strategy loop to start."""
    global trading_runtime, pnl_tracker, position_manager, order_manager
    global reconciliation_loop, lease_manager, strategy_service, startup_result
    config = None
    store = None
    exchange = _binance_exchange_client()
    lease_holder = {"manager": None}
    service_holder = {"service": None}

    def validate_config() -> None:
        nonlocal config
        config = load_config()
        if config.mode is TradingMode.TESTNET:
            raise RuntimeError("TESTNET is not supported by this exchange adapter; refusing to route it to production")
        validate_live_environment(config)
        if config.mode is not TradingMode.PAPER:
            for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET"):
                if not env_value(load_env(), name):
                    raise RuntimeError(f"{name} is required outside PAPER mode")
            if not config.database_url or not config.account_id:
                raise RuntimeError("DATABASE_URL and TRADING_ACCOUNT_ID are required outside PAPER mode")

    def initialize_storage() -> None:
        global trading_runtime, pnl_tracker, position_manager, order_manager
        global reconciliation_loop, lease_manager, strategy_service
        nonlocal store
        logging.basicConfig(
            level=os.getenv("LOG_LEVEL", "INFO").upper(),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        if config.mode is TradingMode.PAPER:
            from aetherforge.store import StateStore
            store = StateStore(ROOT / "aetherforge.db")
        else:
            store = PostgresStateStore(config.database_url)
        account_id = config.account_id or "paper-local"
        resolved_config = config if config.account_id else config.__class__(
            **{**config.__dict__, "account_id": account_id}
        )
        trading_runtime = TradingRuntime(resolved_config, store=store, gate=trading_gate)
        pnl_tracker = PnlTracker(store)
        position_manager = PositionManager(exchange)
        lease_manager = LeaseManager(
            store, account_id, build_instance_id(ROOT), trading_gate,
            ttl_seconds=config.lease_ttl_seconds,
            heartbeat_seconds=config.lease_heartbeat_seconds,
            on_lost=lambda reason: service_holder["service"].stop() if service_holder["service"] else None,
        )
        lease_holder["manager"] = lease_manager
        order_manager = OrderManager(exchange, config.mode, store, lease_manager)
        risk_engine = RiskEngine(config)
        reconciliation_loop = ReconciliationLoop(
            trading_runtime,
            ReconciliationEngine(exchange, store, mode=config.mode),
            interval_seconds=int(os.getenv("RECON_INTERVAL_SECONDS", "30")),
        )
        strategy_service = LiveStrategyService(
            config=config, store=store, order_manager=order_manager,
            runtime=trading_runtime, lease_manager=lease_manager,
            fetch_candles=_fetch_completed_candles,
            fetch_account=_account_data, fetch_position=_fetch_position,
            fetch_user_trades=_fetch_user_trades,
            risk_engine=risk_engine,
        )
        service_holder["service"] = strategy_service

    def verify_broker() -> None:
        _configure_exchange_filters()
        if config.mode is TradingMode.PAPER:
            return
        account = _account_data()
        if account.get("can_trade") is not True:
            raise RuntimeError("broker credentials are valid but account trading permission is disabled")

    def reconcile_broker() -> None:
        if config.mode is TradingMode.PAPER:
            return
        account = _account_data()
        unmanaged_positions = [
            position for position in account.get("positions", [])
            if position.get("symbol") != "XRPUSDT"
            and _is_nonzero_position_amt(position.get("positionAmt"))
        ]
        all_open_orders = binance_signed_request("GET", "/fapi/v1/openOrders")
        if not isinstance(all_open_orders, list):
            raise RuntimeError(f"broker-wide open-orders lookup failed: {all_open_orders!r}")
        unmanaged_orders = [
            order for order in all_open_orders
            if order.get("symbol") != "XRPUSDT"
        ]
        if unmanaged_positions or unmanaged_orders:
            trading_runtime.halt_new_entries("legacy broker positions/orders need manual reconciliation")
            store.record_event(
                "UNMANAGED_BROKER_STATE",
                {
                    "positions": [
                        {"symbol": row.get("symbol"), "positionAmt": row.get("positionAmt")}
                        for row in unmanaged_positions
                    ],
                    "orders": [
                        {"symbol": row.get("symbol"), "orderId": row.get("orderId"), "clientOrderId": row.get("clientOrderId")}
                        for row in unmanaged_orders
                    ],
                },
            )
            raise RuntimeError("non-XRP broker positions/orders require manual reconciliation")
        report = reconciliation_loop.run_once()
        if not report["healthy"]:
            trading_runtime.halt_new_entries("broker reconciliation requires manual review")
            raise RuntimeError(f"broker reconciliation failed: {report}")

    def restore_state() -> None:
        strategy_service.load_persisted_state()

    def warm_up_and_check() -> None:
        if trading_runtime.snapshot()["new_entries_halted"]:
            raise RuntimeError("persistent entry halt is set; operator review and reconciliation are required")
        candles = _fetch_completed_candles()
        if not candles:
            raise RuntimeError("no completed XRPUSDT 15m candles available")
        strategy_service.warm_up()

    coordinator = StartupCoordinator(
        mode=env_value(load_env(), "TRADING_MODE").upper() or "PAPER",
        gate=trading_gate,
        lease=lambda: lease_holder["manager"],
        store=lambda: store,
        steps={
            "config_validation": validate_config,
            "logging_and_storage": initialize_storage,
            "broker_credentials": verify_broker,
            "broker_reconciliation": reconcile_broker,
            "strategy_state": restore_state,
            "strategy_warmup_and_health": warm_up_and_check,
        },
        on_failure=lambda reason: logging.error("Trading remains disabled: %s", reason),
    )
    startup_result = coordinator.run()
    if startup_result.ready:
        try:
            reconciliation_loop.start()
            if config.mode is not TradingMode.PAPER:
                strategy_service.start()
        except Exception as exc:
            trading_gate.disable(f"strategy activation failed: {exc}")
            if strategy_service is not None:
                strategy_service.stop()
            if lease_manager is not None:
                lease_manager.release()
            store.record_event("STRATEGY_ACTIVATION_FAILED", {"error": repr(exc)})
            startup_result = startup_result.__class__(
                False, config.mode.value, "READ_ONLY", startup_result.completed_steps,
                "strategy_activation", f"strategy activation failed: {exc}",
            )


class Handler(BaseHTTPRequestHandler):
    def send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        content_length = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{}"
        try:
            body = json.loads(post_data)
        except Exception:
            body = {}

        if path == "/aetherforge/resume":
            trading_gate.disable("manual resume is disabled; startup recovery must be rerun")
            self.send_json(
                {"ok": False, "message": "Resume is blocked until reconciliation and startup recovery succeed."},
                409,
            )
            return

        if path == "/api/trading/live":
            enabled = body.get("enabled") is True
            if enabled:
                self.send_json(
                    {"ok": False, "message": "Live trading can only be enabled after a full successful startup; restart the service."},
                    409,
                )
                return
            set_env_flag("ENABLE_LIVE_TRADING", False)
            trading_gate.disable("live trading disabled by operator")
            if strategy_service is not None:
                strategy_service.stop()
            if lease_manager is not None:
                lease_manager.release()
            self.send_json({"ok": True, "message": "Live trading disabled.", "controls": trading_controls()})
            return

        if path == "/api/aetherforge/ai/signal":
            self.send_json({"ok": False, "message": "External signal injection is disabled."}, 410)
            return
        if path == "/api/aetherforge/panic-close":
            self.send_json(
                {"ok": False, "message": "Automated panic-close is disabled; reconcile and close through the broker interface."},
                409,
            )
            return

        if path == "/api/strategy/start":
            if startup_result is None or not startup_result.ready or strategy_service is None:
                self.send_json({"ok": False, "message": "Strategy is not ready; startup preflight did not complete."}, 409)
                return
            if startup_result.mode == TradingMode.PAPER.value:
                self.send_json(
                    {"ok": False, "message": "Strategy execution is disabled in PAPER mode; simulated execution is not implemented."},
                    409,
                )
                return
            if body.get("symbol", "XRPUSDT").upper() != "XRPUSDT":
                self.send_json({"ok": False, "message": "Only XRPUSDT is supported."}, 400)
                return
            if not trading_gate.snapshot()["enabled"] or lease_manager is None or not lease_manager.active:
                self.send_json({"ok": False, "message": "The strategy cannot resume without its active startup gate and account lease."}, 409)
                return
            strategy_service.start()
            self.send_json({"ok": True, "strategy": strategy_service.status()})
            return
        if path == "/api/strategy/stop":
            if strategy_service is not None:
                strategy_service.stop()
            self.send_json({"ok": True, "message": "Strategy loop stopped.", "strategy": strategy_service.status() if strategy_service else None})
            return

        if path == "/api/order/place":
            self.send_json({"ok": False, "message": "Manual order placement is disabled; orders are strategy-owned."}, 410)
            return

        if path == "/api/position/close":
            self.send_json({"ok": False, "message": "Manual position changes are disabled; use broker recovery procedures."}, 410)
            return

        if path == "/api/account/hedge-mode":
            self.send_json({"ok": False, "message": "Account position mode changes are disabled by the trading service."}, 410)
            return

        if path == "/api/trading/execute":
            self.send_json({"ok": False, "message": "Manual strategy execution is disabled."}, 410)
            return

        self.send_json({"ok": False, "message": "Not found."}, 404)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/aetherforge/") and path != "/api/aetherforge/market" and trading_runtime is None:
            self.send_json(
                {"ok": False, "startup": startup_result.__dict__ if startup_result else None, "message": "Trading storage is unavailable; service is read-only."},
                503,
            )
            return

        if path == "/api/account":
            account_info = get_real_account_info()
            self.send_json(account_info, 200 if account_info.get("ok") else 503)
            return

        if path == "/api/account/hedge-mode":
            res = binance_signed_request("GET", "/fapi/v1/positionSide/dual")
            self.send_json({"ok": True, "hedge_mode": res.get("dualSidePosition", True), "raw": res})
            return

        if path.startswith("/api/bot/"):
            self.send_json({"ok": False, "message": "Legacy strategy endpoints have been removed."}, 410)
            return

        if path == "/api/trading/settings":
            self.send_json({"ok": True, "controls": trading_controls(), "startup": startup_result.__dict__ if startup_result else None})
            return

        if path == "/api/system/status":
            self.send_json({
                "ok": True,
                "controls": trading_controls(),
                "startup": startup_result.__dict__ if startup_result else None,
                "strategy": strategy_service.status() if strategy_service else None,
                "runtime": trading_runtime.snapshot() if trading_runtime else None,
                "warnings": [
                    "Trading control routes require authentication before network exposure.",
                ],
            })
            return

        if path == "/aetherforge/health":
            if trading_runtime is None or reconciliation_loop is None:
                self.send_json({"ok": False, "startup": startup_result.__dict__ if startup_result else None}, 503)
                return
            snapshot = reconciliation_loop.last_run() or reconciliation_loop.run_once()
            safety = evaluate_safety(trading_runtime.config.mode.value)
            self.send_json({'ok': True, 'safety': safety.__dict__, 'reconciliation': snapshot, 'runtime': trading_runtime.snapshot()})
            return

        if path == "/aetherforge/kill":
            if trading_runtime is None:
                self.send_json({"ok": False, "message": "Trading storage is unavailable."}, 503)
                return
            trading_runtime.halt_new_entries('manual kill via /aetherforge/kill')
            trading_gate.disable("manual kill via /aetherforge/kill")
            self.send_json({'ok': True, 'halted': True, 'snapshot': trading_runtime.snapshot()})
            return

        if path == "/aetherforge/resume":
            self.send_json(
                {"ok": False, "message": "Resume requires a full restart and successful reconciliation."},
                409,
            )
            return

        if path == "/gumloop/data/platform":
            import concurrent.futures as cf

            # Fetch XRPUSDT market data without blocking the dashboard request.
            def _spot_price():
                try:
                    t0 = time.time()
                    req = urllib.request.Request(f"{BASE_URL}/fapi/v1/ticker/price?symbol=XRPUSDT", headers={"User-Agent": "AetherForge/1.0"})
                    with urllib.request.urlopen(req, timeout=4) as r:
                        return float(json.load(r).get("price") or 0), int((time.time() - t0) * 1000)
                except Exception:
                    return None, None

            # Fetch account info + user trades concurrently (futures, non-blocking)
            def _account():
                return get_real_account_info()

            with cf.ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(_spot_price)
                acc = ex.submit(_account)
                try:
                    live_price, latency_ms = f1.result(timeout=6)
                except Exception:
                    live_price, latency_ms = None, None
                real_acc = acc.result(timeout=6)

            # Candles are intentionally unavailable until a real Futures kline
            # provider is connected; never display generated trading data.
            charts = {}

            strategy_snapshot = strategy_service.status() if strategy_service else {
                "strategy_id": "HTF_SWEEP_CISD_SAFE",
                "strategy_version": "1.0",
                "symbol": "XRPUSDT",
                "timeframe": "15m",
                "running": False,
                "error": startup_result.reason if startup_result and not startup_result.ready else None,
            }
            performance_payload = build_live_performance_payload(strategy_snapshot)
            payload = {
                "ok": True,
                "errors": [],
                "generated_at": time.strftime("%Y-%m-%d %H:%M:%S IST"),
                "account_real": real_acc,
                "live_trading_enabled": live_trading_enabled(),
                "trading_controls": trading_controls(),
                "startup": startup_result.__dict__ if startup_result else None,
                "runtime": trading_runtime.snapshot() if trading_runtime else None,
                "strategy": strategy_snapshot,
                "performance": performance_payload,
                "trade_history": build_trade_history_payload(
                    real_acc,
                    None if startup_result and startup_result.ready else [],
                ),
                "live_console": read_recent_bot_events(10),
                "cycle": {"id": "cycle-htf-sweep-cisd", "strategies_evaluated": 1},
                "settings": {
                    "mode": trading_runtime.config.mode.value if trading_runtime else (env_value(load_env(), "TRADING_MODE").upper() or "PAPER"),
                    "data_source": "https://fapi.binance.com",
                    "risk_cap": 0.01,
                    "default_small_lot": "risk-sized XRP",
                },
                "latency_ms": latency_ms or 38,
                "market": {
                    "last": live_price,
                    "change_pct": None,
                    "change": None,
                    "high": None,
                    "low": None,
                    "volume": None,
                },
                "charts": charts,
                "summary": {
                    "top_score": None,
                    "best_strategy": None,
                    "best_direction": None,
                    "signal_count": 0,
                    "active_count": 0,
                },
                "regime": {},
                "recommendation": {
                    "name": None,
                    "why": "No strategy recommendation is available until real market data is healthy.",
                },
                "indicators": {},
                "leaderboard": [],
            }

            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/aetherforge/symbols":
            self.send_json({"ok": True, "symbols": trading_runtime.snapshot()["symbols"]})
            return
        if path == "/api/aetherforge/market":
            import concurrent.futures
            def _fetch(sym):
                for attempt in range(2):
                    try:
                        req = urllib.request.Request(f"{BASE_URL}/fapi/v1/ticker/24hr?symbol={sym}", headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(req, timeout=4) as r:
                            j=json.loads(r.read().decode())
                            return sym, {"price": float(j.get("lastPrice",0)), "change_pct": float(j.get("priceChangePercent",0)), "high": float(j.get("highPrice",0)), "low": float(j.get("lowPrice",0)), "volume": float(j.get("volume",0)), "stale": False}
                    except Exception as e:
                        if attempt==1:
                            return sym, {"price": None, "change_pct": None, "high": None, "low": None, "volume": None, "stale": True, "error": str(e)[:120]}
                        time.sleep(0.35)
                return sym, {"price": None, "change_pct": None, "high": None, "low": None, "volume": None, "stale": True}
            tickers={}
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
                futs={ex.submit(_fetch,s):s for s in ["XRPUSDT"]}
                for f in concurrent.futures.as_completed(futs):
                    try:
                        sym, data = f.result(timeout=5)
                        tickers[sym]=data
                    except Exception:
                        pass
            for s in ["XRPUSDT"]:
                tickers.setdefault(s, {"price": None, "change_pct": None, "high": None, "low": None, "volume": None, "stale": True})
            symbols = (
                trading_runtime.snapshot()["symbols"]
                if trading_runtime is not None
                else [{
                    "symbol": "XRPUSDT",
                    "strategy_id": "HTF_SWEEP_CISD_SAFE",
                    "timeframe": "15m",
                    "enabled": True,
                }]
            )
            self.send_json({"ok": True, "market_data": market_data_service.snapshot(), "tickers": tickers, "symbols": symbols, "refreshed_at": int(time.time()*1000)})
            return
        if path == "/api/aetherforge/positions":
            if position_manager is None:
                self.send_json({"ok": False, "message": "Position service is unavailable."}, 503)
                return
            self.send_json({"ok": True, "positions": position_manager.fetch_all(["XRPUSDT"]), "account": get_real_account_info()})
            return
        if path == "/api/aetherforge/orders":
            qs = urllib.parse.parse_qs(parsed.query)
            sym = qs.get("symbol", [None])[0]
            self.send_json({"ok": True, "orders": trading_runtime.store.orders_for(sym)})
            return
        if path == "/api/aetherforge/trades":
            self.send_json({"ok": True, "trades": trading_runtime.store.all_trades(100), "recent_events": trading_runtime.store.recent_events(20)})
            return
        if path == "/api/aetherforge/ai":
            self.send_json({"ok": True, "ai": ai_engine.snapshot()})
            return
        if path == "/api/aetherforge/risk":
            try:
                if pnl_tracker is None:
                    raise RuntimeError("risk service is unavailable")
                acc = get_real_account_info()
                if not acc.get("ok"):
                    raise RuntimeError(f"broker account request failed: {acc.get('error_detail')!r}")
                equity = float(acc.get("total_wallet_balance") or 0)
                if equity <= 0:
                    raise RuntimeError("verified broker equity must be positive")
                snap = pnl_tracker.snapshot(trading_runtime.config, equity=equity, open_symbols=[p["symbol"] for p in acc.get("positions",[])])
                limits = {
                    "mode": trading_runtime.config.mode.value,
                    "risk_per_trade": trading_runtime.config.risk_per_trade,
                    "daily_loss_limit": trading_runtime.config.daily_loss_limit,
                    "max_portfolio_risk": trading_runtime.config.max_portfolio_risk,
                    "max_daily_trades": trading_runtime.config.max_daily_trades,
                    "max_notional_usdt": trading_runtime.config.max_notional_usdt,
                    "data_stale_seconds": trading_runtime.config.data_stale_seconds,
                    "symbols": [{"symbol": s.symbol, "strategy_id": s.strategy_id, "timeframe": s.timeframe, "enabled": s.enabled} for s in trading_runtime.config.symbols],
                }
                self.send_json({"ok": True, "risk": {"equity": equity, "daily_pnl": snap.daily_realized_pnl, "daily_trades": snap.daily_trade_count, "open_positions": snap.open_positions, "gross_notional": snap.gross_notional, "limits": limits}, "safety": evaluate_safety(trading_runtime.config.mode.value).__dict__})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, 500)
            return
        if path == "/api/aetherforge/health":
            if reconciliation_loop is None:
                self.send_json({"ok": False, "message": "Reconciliation service is unavailable."}, 503)
                return
            recon = reconciliation_loop.last_run() or reconciliation_loop.run_once()
            self.send_json({"ok": True, "runtime": trading_runtime.snapshot(), "market": market_data_service.snapshot(), "recon": recon, "startup": startup_result.__dict__ if startup_result else None, "strategy": strategy_service.status() if strategy_service else None, "safety": evaluate_safety(trading_runtime.config.mode.value).__dict__, "ai": ai_engine.snapshot()})
            return
        if path == "/api/aetherforge/snapshot":
            self.send_json({"ok": True, "runtime": trading_runtime.snapshot(), "market": market_data_service.snapshot(), "ai": ai_engine.snapshot(), "store_trades": trading_runtime.store.all_trades(20)})
            return
        if path == "/api/strategy/status":
            self.send_json({
                "ok": True,
                "strategy": strategy_service.status() if strategy_service else None,
                "startup": startup_result.__dict__ if startup_result else None,
                "supported": ["XRPUSDT"],
                "available_strategies": ["HTF_SWEEP_CISD_SAFE"],
            })
            return
        if path.startswith("/api/strategy/status/"):
            sym = path.split("/")[-1].upper()
            if sym != "XRPUSDT":
                self.send_json({"ok": False, "message": "Only XRPUSDT is supported."}, 404)
                return
            self.send_json({"ok": True, "state": strategy_service.status() if strategy_service else None})
            return

        BLOCKED = {".env", ".db", ".py", ".pyc", ".sqlite", ".json", ".log", ".err", ".template", ".pkl", ".csv", ".md"}
        if path in {"/", ""}:
            file_path = ROOT / "index.html"
        else:
            clean = path.lstrip("/")
            if any(clean.endswith(ext) for ext in BLOCKED) or clean.startswith("."):
                self.send_response(403)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            file_path = ROOT / clean

        if file_path.exists() and file_path.is_file():
            mime_type, _ = mimetypes.guess_type(str(file_path))
            body = file_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime_type or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not found")

    def log_message(self, format, *args):
        return


def main():
    port = int(os.getenv("PORT", 8000))
    host = os.getenv("HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), Handler)
    try:
        initialize_trading_app()
        logging.info("Serving dashboard at http://%s:%s; startup=%s", host, port, startup_result.status)
        server.serve_forever()
    finally:
        server.server_close()
        if strategy_service is not None:
            strategy_service.stop()
        if reconciliation_loop is not None:
            reconciliation_loop.stop()
        if lease_manager is not None:
            lease_manager.release()


if __name__ == "__main__":
    main()
