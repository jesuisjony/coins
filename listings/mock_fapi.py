"""A tiny Binance USDT-M futures account for tests and `bench`: FakeAccount answers the endpoints the
executor uses, and MockFapi serves it over loopback HTTP/1.1 keep-alive with a configurable delay.
No real exchange is ever contacted."""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SYM = "BTWUSDT"
FILL_MS = 1_800_000_002_000
EXCHANGE_INFO = {"symbols": [{"symbol": SYM, "filters": [
    {"filterType": "PRICE_FILTER", "tickSize": "0.0001", "minPrice": "0.0001", "maxPrice": "1000"},
    {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1", "maxQty": "10000000"},
    {"filterType": "MARKET_LOT_SIZE", "stepSize": "1", "minQty": "1", "maxQty": "500000"},
    {"filterType": "MIN_NOTIONAL", "notional": "5"}]}]}
UNKNOWN_ORDER = (400, {"code": -2013, "msg": "Order does not exist."})


class FakeAccount:
    """One-symbol account. Call it with {"method", "path", "params"}; it returns (status, body[, headers])."""

    def __init__(self, positions=None, mark="0.1234", dual=False, lose_order_response=False, ack_status="FILLED",
                 symbol=SYM):
        self.lose_order_response = lose_order_response
        self.ack_status = ack_status
        self.symbol = symbol
        self.positions = positions if positions is not None else []
        self.orders: dict[str, dict] = {}
        self.algo: list[dict] = []
        self.mark, self.dual = mark, dual
        self.fail_next: dict[str, list] = {}  # "METHOD /path" -> list of (status, body, headers)
        self.lock = threading.Lock()

    def __call__(self, req):
        with self.lock:
            return self._answer(req)

    def _answer(self, req):
        key = f"{req['method']} {req['path']}"
        if self.fail_next.get(key):
            return self.fail_next[key].pop(0)
        p = req["params"]
        if key == "GET /fapi/v1/time":
            return 200, {"serverTime": int(time.time() * 1000)}
        if key == "GET /fapi/v1/order":
            o = self.orders.get(p["origClientOrderId"])
            return (200, o) if o else UNKNOWN_ORDER
        if key == "GET /fapi/v1/positionSide/dual":
            return 200, {"dualSidePosition": self.dual}
        if key == "GET /fapi/v3/positionRisk":
            return 200, self.positions
        if key == "POST /fapi/v1/leverage":
            return 200, {"leverage": int(p["leverage"]), "symbol": p["symbol"]}
        if key == "POST /fapi/v1/marginType":
            return 400, {"code": -4046, "msg": "No need to change margin type."}
        if key == "GET /fapi/v1/premiumIndex":
            return 200, {"markPrice": self.mark}
        if key == "GET /fapi/v1/exchangeInfo":
            return 200, EXCHANGE_INFO
        if key == "POST /fapi/v1/order":
            qty = p["quantity"]
            filled = {"clientOrderId": p["newClientOrderId"], "status": "FILLED", "avgPrice": "0.12345",
                      "executedQty": qty, "updateTime": FILL_MS}
            self.orders[p["newClientOrderId"]] = filled
            amt = Decimal(qty) * (-1 if p["side"] == "SELL" else 1)
            self.positions = [{"symbol": self.symbol, "positionAmt": str(Decimal(self._amt()) + amt), "notional": "-24.9"}]
            if self.lose_order_response:
                self.lose_order_response = False
                return 503, {"code": -1001, "msg": "Internal error; unable to process your request."}
            if self.ack_status != "FILLED":
                return 200, {**filled, "status": self.ack_status, "avgPrice": "0", "executedQty": "0"}
            return 200, filled
        if key == "GET /fapi/v1/openAlgoOrders":
            return 200, list(self.algo)
        if key == "POST /fapi/v1/algoOrder":
            self.algo.append({"clientAlgoId": p["clientAlgoId"], "algoStatus": "NEW", "triggerPrice": p["triggerPrice"],
                              "quantity": p["quantity"]})
            return 200, {"algoId": len(self.algo), "clientAlgoId": p["clientAlgoId"]}
        if key == "DELETE /fapi/v1/algoOrder":
            self.algo = [a for a in self.algo if a["clientAlgoId"] != p["clientAlgoId"]]
            return 200, {"clientAlgoId": p["clientAlgoId"], "code": "200"}
        if key == "GET /fapi/v1/userTrades":
            return 200, [{"side": "SELL", "price": "0.12345", "qty": "202", "time": FILL_MS - 2000},
                         {"side": "BUY", "price": "0.1490", "qty": "202", "time": FILL_MS + 178_000}]
        raise AssertionError(key)

    def _amt(self):
        return next((p["positionAmt"] for p in self.positions if p["symbol"] == self.symbol), "0")


class MockFapi:
    """Serve an account on 127.0.0.1 (ephemeral port) with delay_ms of simulated latency per request.
    Records every request as {"method", "path", "params", "query", "headers", "mono_ns"}."""

    def __init__(self, account=None, delay_ms: float = 0.0):
        self.account = account or FakeAccount()
        self.delay_s = delay_ms / 1000
        self.requests: list[dict] = []
        self.connections = 0
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True  # else headers and body wait on the client's delayed ACK

            def setup(self):
                super().setup()
                mock.connections += 1

            def _serve(self):
                u = urllib.parse.urlsplit(self.path)
                req = {"method": self.command, "path": u.path, "query": u.query, "headers": dict(self.headers),
                       "params": dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True)),
                       "mono_ns": time.monotonic_ns()}
                mock.requests.append(req)
                if mock.delay_s:
                    time.sleep(mock.delay_s)
                out = mock.account(req)
                body = json.dumps(out[1]).encode()
                self.send_response(out[0])
                for k, v in (out[2] if len(out) > 2 else {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_DELETE = _serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "MockFapi":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()

    def paths(self) -> list[str]:
        return [f"{r['method']} {r['path']}" for r in self.requests]


def env_for(url: str) -> dict:
    """Executor env for a MockFapi: placeholder keys, and the live gate opened for the loopback URL only."""
    if not url.startswith("http://127.0.0.1:"):
        raise ValueError("mock env is for a loopback MockFapi only")
    return {"BINANCE_FUTURES_API_KEY": "mock-key", "BINANCE_FUTURES_API_SECRET": "mock-secret",
            "BINANCE_FUTURES_BASE_URL": url, "LISTINGS_LIVE": "true",
            "LISTINGS_HARD_MAX_USD_PER_TRADE": "20", "LISTINGS_HARD_MAX_USD_TOTAL": "50"}
